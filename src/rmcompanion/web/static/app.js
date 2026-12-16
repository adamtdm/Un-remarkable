// reMarkable Companion Web UI Client

// --- Global 401 API Token Prompt & Retry ---
if (typeof window !== "undefined" && typeof window.fetch === "function") {
  const _nativeFetch = window.fetch.bind(window);
  let _apiTokenPromptPromise = null;

  function requestApiTokenSession() {
    if (_apiTokenPromptPromise) return _apiTokenPromptPromise;
    _apiTokenPromptPromise = new Promise((resolve) => {
      const modal = document.getElementById("api-token-modal");
      const form = document.getElementById("api-token-form");
      const input = document.getElementById("api-token-input");
      const errEl = document.getElementById("api-token-error");
      const submitBtn = document.getElementById("btn-api-token-submit");
      if (!modal || !form || !input) {
        _apiTokenPromptPromise = null;
        resolve(false);
        return;
      }
      input.value = "";
      if (errEl) {
        errEl.textContent = "";
        errEl.style.display = "none";
      }
      modal.style.display = "flex";
      setTimeout(() => input.focus(), 30);

      async function onSubmit(e) {
        e.preventDefault();
        const token = input.value.trim();
        if (!token) return;
        if (submitBtn) submitBtn.disabled = true;
        if (errEl) {
          errEl.textContent = "";
          errEl.style.display = "none";
        }
        try {
          const res = await _nativeFetch("/api/auth/session", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token }),
          });
          if (res.ok) {
            form.removeEventListener("submit", onSubmit);
            modal.style.display = "none";
            input.value = "";
            _apiTokenPromptPromise = null;
            resolve(true);
            if (typeof fetchStatus === "function") fetchStatus();
            return;
          }
          const data = await res.json().catch(() => ({}));
          if (errEl) {
            errEl.textContent = data.detail || "Invalid token";
            errEl.style.display = "block";
          }
          input.select();
        } catch (_) {
          if (errEl) {
            errEl.textContent = "Could not reach server";
            errEl.style.display = "block";
          }
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      }

      form.addEventListener("submit", onSubmit);
    });
    return _apiTokenPromptPromise;
  }

  window.fetch = async function wrappedFetch(input, init) {
    const res = await _nativeFetch(input, init);
    if (res.status !== 401) return res;
    const urlStr = typeof input === "string" ? input : (input && input.url ? input.url : String(input));
    if (urlStr.includes("/api/auth/session")) return res;
    const unlocked = await requestApiTokenSession();
    if (!unlocked) return res;
    return _nativeFetch(input, init);
  };
}

const state = {
  currentFolder: "",
  folderPath: [{ id: "", name: "Home" }],
  currentFilter: "",
  currentDoc: null,
  currentPageIdx: 0,
  pageDarkMode: true,
  fitMode: "fit-page",
  epubMode: false,
  epubManifest: null,
  epubChapterIdx: 0,
  epubFontScale: Math.min(2.0, Math.max(0.7, Number(localStorage.getItem("rmc_epub_font_scale")) || 1.0)),
  pageTurnMode: localStorage.getItem("rmc_page_turn_mode") || "both",
  appTheme: localStorage.getItem("rmc_theme") || "dark",
  themePreference: localStorage.getItem("rmc_theme_pref") || "auto",
  accentPreset: localStorage.getItem("rmc_accent_preset") || "default",
  customAccentHex: localStorage.getItem("rmc_accent_custom") || "#FF4D94",
  viewMode: localStorage.getItem("rmc_view_mode") || "grid",
  allDocs: [],
  currentRenderedDocs: [],
  searchOnlyNotes: false,
  syncDrawerOpen: false,
  activeConverterJobId: null,
  converterPollInterval: null,
  currentSort: "modified-desc",
  currentTaskFilter: "open",
  isFullscreen: false,
  hudTimeout: null,
  pageIndicatorTimeout: null,
  qcMode: "task",
  currentView: "library",
  draggedDoc: null,
  draggedDocs: [],
  selectionMode: false,
  selectedDocIds: new Set(),
  lastSelectedDocId: null,
};

// 5-stop slider profiles
const CONVERTER_PROFILES = {
  1: {
    name: "Stop 1: Smallest (~75% reduction)",
    desc: "Max 1600px height, JPEG q65. Ultra-lightweight, fastest page turn latency, minimal memory usage. Great for large 400+ page comic volumes.",
  },
  2: {
    name: "Stop 2: Compact (~65% reduction)",
    desc: "Max 1920px height, JPEG q72. Snappy paging with sharp comic legibility. ~120-150 MB for full omnibuses.",
  },
  3: {
    name: "Stop 3: Balanced - Recommended",
    desc: "1:1 native reMarkable pixel match. Optimal balance of razor-sharp art and smooth e-ink caching.",
  },
  4: {
    name: "Stop 4: Sharp (~40% reduction)",
    desc: "Max 2560px height, JPEG q88. Extra fine fidelity for high-detail line work and complex technical diagrams.",
  },
  5: {
    name: "Stop 5: Best (~10% reduction)",
    desc: "Max 3000px height, JPEG q92. Maximum archival fidelity preserving full original scan data.",
  },
};

// Crisp monochrome vector icons
const ICONS = {
  notebook: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"></path><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"></path></svg>`,
  pdf: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="9" y1="15" x2="15" y2="15"></line></svg>`,
  epub: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"></path><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"></path></svg>`,
  folder: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg>`,
  open: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"></path><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"></path></svg>`,
  readTab: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>`,
  move: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path><polyline points="12 11 12 17"></polyline><polyline points="9 14 15 14"></polyline></svg>`,
  optimize: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="2" width="16" height="20" rx="2" ry="2"></rect><circle cx="12" cy="18" r="1"></circle></svg>`,
  exclude: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"></line></svg>`,
  check: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`,
  download: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>`,
  copy: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>`,
  delete: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>`,
  quickCapture: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>`,
  sync: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path><path d="M3 3v5h5"></path><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"></path><path d="M16 21h5v-5"></path></svg>`,
  tasks: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 11 12 14 22 4"></polyline><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"></path></svg>`,
  settings: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"></path></svg>`,
  theme: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor"></path></svg>`,
  grid: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7"></rect><rect x="14" y="3" width="7" height="7"></rect><rect x="14" y="14" width="7" height="7"></rect><rect x="3" y="14" width="7" height="7"></rect></svg>`,
  list: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"></line><line x1="8" y1="12" x2="21" y2="12"></line><line x1="8" y1="18" x2="21" y2="18"></line><line x1="3" y1="6" x2="3.01" y2="6"></line><line x1="3" y1="12" x2="3.01" y2="12"></line><line x1="3" y1="18" x2="3.01" y2="18"></line></svg>`,
  star: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon></svg>`,
  starFilled: `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon></svg>`,
  rename: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"></path><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"></path></svg>`,
  restore: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"></polyline><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path></svg>`,
};

// --- Sleek Scandinavian Toast Notification System ---
function showToast(message, type = "info", duration = 3500, options = {}) {
  let container = document.getElementById("toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "toast-container";
    container.className = "toast-container";
    container.setAttribute("aria-live", "polite");
    container.setAttribute("aria-atomic", "true");
    document.body.appendChild(container);
  }

  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;

  const iconMap = {
    success: `<svg class="toast-icon-svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`,
    error: `<svg class="toast-icon-svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>`,
    warning: `<svg class="toast-icon-svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>`,
    info: `<svg class="toast-icon-svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>`,
  };

  const iconHtml = iconMap[type] || iconMap.info;
  const hasAction = Boolean(options && options.actionLabel && typeof options.onAction === "function");

  toast.innerHTML = `
    <span class="toast-icon">${iconHtml}</span>
    <span class="toast-message">${escapeHtml(String(message))}</span>
    ${hasAction ? `<button type="button" class="toast-action-btn">${escapeHtml(String(options.actionLabel))}</button>` : ""}
    <button type="button" class="toast-close" aria-label="Dismiss">✕</button>
  `;

  let dismissTimeout = null;

  function dismiss() {
    if (dismissTimeout) clearTimeout(dismissTimeout);
    toast.classList.add("toast-exiting");
    toast.addEventListener("animationend", () => {
      toast.remove();
    }, { once: true });
    setTimeout(() => toast.remove(), 350);
  }

  if (hasAction) {
    const actionBtn = toast.querySelector(".toast-action-btn");
    actionBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      actionBtn.disabled = true;
      try {
        await options.onAction();
      } finally {
        dismiss();
      }
    });
  }

  toast.querySelector(".toast-close").addEventListener("click", (e) => {
    e.stopPropagation();
    dismiss();
  });

  toast.addEventListener("mouseenter", () => {
    if (dismissTimeout) clearTimeout(dismissTimeout);
  });

  toast.addEventListener("mouseleave", () => {
    dismissTimeout = setTimeout(dismiss, 1800);
  });

  container.appendChild(toast);
  dismissTimeout = setTimeout(dismiss, duration);
}

// Seamlessly route standard alerts to sleek toasts
window.alert = (msg) => showToast(String(msg), "info");

// --- DOM Elements ---
const el = {
  btnSyncStatus: document.getElementById("btn-sync-status"),
  syncStatusDot: document.getElementById("sync-status-dot"),
  syncIconSvg: document.getElementById("sync-icon-svg"),
  btnSyncNow: document.getElementById("btn-sync-now"),
  syncDrawer: document.getElementById("sync-drawer"),
  btnSyncDrawerClose: document.getElementById("btn-sync-drawer-close"),
  syncDrawerStage: document.getElementById("sync-drawer-stage"),
  syncProgressBar: document.getElementById("sync-progress-bar"),
  syncProgressText: document.getElementById("sync-progress-text"),
  syncBytesText: document.getElementById("sync-bytes-text"),
  syncActiveFile: document.getElementById("sync-active-file"),
  syncUpdatedCounter: document.getElementById("sync-updated-counter"),
  syncActivityList: document.getElementById("sync-activity-list"),

  btnNewNotebook: document.getElementById("btn-new-notebook"),
  btnNewDropdownToggle: document.getElementById("btn-new-dropdown-toggle"),
  newItemDropdown: document.getElementById("new-item-dropdown"),
  menuNewNote: document.getElementById("menu-new-note"),
  menuQuickCapture: document.getElementById("menu-quick-capture"),
  menuNewFolder: document.getElementById("menu-new-folder"),
  menuBulkImport: document.getElementById("menu-bulk-import"),

  btnViewGrid: document.getElementById("btn-view-grid"),
  btnViewList: document.getElementById("btn-view-list"),

  commandPaletteModal: document.getElementById("command-palette-modal"),
  commandPaletteInput: document.getElementById("command-palette-input"),
  commandPaletteResults: document.getElementById("command-palette-results"),

  bulkImportModal: document.getElementById("bulk-import-modal"),
  btnBulkImportClose: document.getElementById("btn-bulk-import-close"),
  btnBulkImportCancel: document.getElementById("btn-bulk-import-cancel"),
  btnBulkImportSubmit: document.getElementById("btn-bulk-import-submit"),
  bulkImportFiles: document.getElementById("bulk-import-files"),
  bulkImportDevice: document.getElementById("bulk-import-device"),
  bulkImportFolder: document.getElementById("bulk-import-folder"),
  bulkImportFileCount: document.getElementById("bulk-import-file-count"),
  bulkImportStatus: document.getElementById("bulk-import-status"),

  themeChoiceAuto: document.getElementById("theme-choice-auto"),
  themeChoiceDark: document.getElementById("theme-choice-dark"),
  themeChoiceLight: document.getElementById("theme-choice-light"),
  turnModeSwipe: document.getElementById("turn-mode-swipe"),
  turnModeTap: document.getElementById("turn-mode-tap"),
  turnModeBoth: document.getElementById("turn-mode-both"),
  btnCopyMcpConfig: document.getElementById("btn-copy-mcp-config"),
  btnCopyMcpUrl: document.getElementById("btn-copy-mcp-url"),
  btnCopyMcpSse: document.getElementById("btn-copy-mcp-sse"),
  btnCopyMcpSsh: document.getElementById("btn-copy-mcp-ssh"),
  btnCopyMcpProxy: document.getElementById("btn-copy-mcp-proxy"),
  btnSettingsRescanLibrary: document.getElementById("btn-settings-rescan-library"),
  settingsRescanStatus: document.getElementById("settings-rescan-status"),

  btnThemeToggle: document.getElementById("btn-theme-toggle"),
  authBanner: document.getElementById("auth-banner"),
  btnAuthOpen: document.getElementById("btn-auth-open"),
  btnBannerConnect: document.getElementById("btn-banner-connect"),
  authModal: document.getElementById("auth-modal"),
  authCodeInput: document.getElementById("auth-code-input"),
  authError: document.getElementById("auth-error"),
  btnAuthSubmit: document.getElementById("btn-auth-submit"),
  btnAuthCancel: document.getElementById("btn-auth-cancel"),

  breadcrumbs: document.getElementById("breadcrumbs"),
  docGrid: document.getElementById("doc-grid"),
  filterTabs: document.querySelectorAll(".filter-tab"),
  folderOptionsContainer: document.getElementById("folder-options-container"),
  btnFolderOptions: document.getElementById("btn-folder-options"),
  folderOptionsMenu: document.getElementById("folder-options-menu"),
  menuFolderExclude: document.getElementById("menu-folder-exclude"),
  menuFolderNewSubfolder: document.getElementById("menu-folder-new-subfolder"),
  menuFolderMove: document.getElementById("menu-folder-move"),
  btnSelectMode: document.getElementById("btn-select-mode"),
  folderExcludeLabel: document.getElementById("folder-exclude-label"),
  btnOpenConverter: document.getElementById("btn-open-converter"),

  searchInput: document.getElementById("search-input"),
  btnSearchClear: document.getElementById("btn-search-clear"),
  searchDropdown: document.getElementById("search-dropdown"),
  brandHome: document.getElementById("brand-home"),
  selectSort: document.getElementById("select-sort"),

  // Reader elements
  readerView: document.getElementById("reader-view"),
  readerHeader: document.getElementById("reader-header"),
  readerNav: document.getElementById("reader-nav"),
  readerTitle: document.getElementById("reader-title"),
  readerPageIndicator: document.getElementById("reader-page-indicator"),
  readerPageDisplay: document.getElementById("reader-page-display"),
  readerPageLabel: document.getElementById("reader-page-label"),
  readerPageLabelEdit: document.getElementById("reader-page-label-edit"),
  readerPageCurrent: document.getElementById("reader-page-current"),
  readerPageTotal: document.getElementById("reader-page-total"),
  readerPageJumpForm: document.getElementById("reader-page-jump-form"),
  readerPageInput: document.getElementById("reader-page-input"),
  readerPageTotalEdit: document.getElementById("reader-page-total-edit"),
  readerPageSpinner: document.getElementById("reader-page-spinner"),
  btnPagePrev: document.getElementById("btn-page-prev"),
  btnPageNext: document.getElementById("btn-page-next"),
  btnReaderClose: document.getElementById("btn-reader-close"),
  btnReaderCloseText: document.getElementById("btn-reader-close-text"),
  btnReaderExcludeToggle: document.getElementById("btn-reader-exclude-toggle"),
  btnReaderMove: document.getElementById("btn-reader-move"),
  btnReaderConvert: document.getElementById("btn-reader-convert"),
  btnFitToggle: document.getElementById("btn-fit-toggle"),
  btnTwoPageToggle: document.getElementById("btn-two-page-toggle"),
  btnReaderContents: document.getElementById("btn-reader-contents"),
  btnReaderContentsMobile: document.getElementById("btn-reader-contents-mobile"),
  btnReaderBookmark: document.getElementById("btn-reader-bookmark"),
  btnReaderRtl: document.getElementById("btn-reader-rtl"),
  btnReaderCover: document.getElementById("btn-reader-cover"),
  readerRtlLabel: document.getElementById("reader-rtl-label"),
  readerCoverLabel: document.getElementById("reader-cover-label"),
  readerSidePanel: document.getElementById("reader-side-panel"),
  sidePanelBody: document.getElementById("side-panel-body"),
  btnSidePanelClose: document.getElementById("btn-side-panel-close"),
  readerScrubber: document.getElementById("reader-scrubber"),
  readerScrubberBubble: document.getElementById("reader-scrubber-bubble"),
  btnPageDarkToggle: document.getElementById("btn-page-dark-toggle"),
  btnExportPdf: document.getElementById("btn-export-pdf"),
  btnReaderFullscreen: document.getElementById("btn-reader-fullscreen"),
  btnFullscreenLabel: document.getElementById("btn-fullscreen-label"),
  btnReaderMoreDesktop: document.getElementById("btn-reader-more-desktop"),
  readerMoreMenuDesktop: document.getElementById("reader-more-menu-desktop"),
  btnReaderOpenTab: document.getElementById("btn-reader-open-tab"),
  readerCanvasWrapper: document.getElementById("reader-canvas-wrapper"),
  readerEpubWrapper: document.getElementById("reader-epub-wrapper"),
  readerEpubFrame: document.getElementById("reader-epub-frame"),
  epubFontControls: document.getElementById("epub-font-controls"),
  btnEpubFontDown: document.getElementById("btn-epub-font-down"),
  btnEpubFontUp: document.getElementById("btn-epub-font-up"),
  epubFontScaleLabel: document.getElementById("epub-font-scale-label"),
  btnEpubLayoutToggle: document.getElementById("btn-epub-layout-toggle"),
  readerContent: document.getElementById("reader-content"),
  readerClickZones: document.getElementById("reader-click-zones"),
  zonePrev: document.getElementById("zone-prev"),
  zoneCenter: document.getElementById("zone-center"),
  zoneNext: document.getElementById("zone-next"),

  // Converter elements
  converterModal: document.getElementById("converter-modal"),
  converterDevice: document.getElementById("converter-device"),
  btnConverterClose: document.getElementById("btn-converter-close"),
  btnConverterCancel: document.getElementById("btn-converter-cancel"),
  btnConverterStart: document.getElementById("btn-converter-start"),
  converterDocName: document.getElementById("converter-doc-name"),
  converterDocId: document.getElementById("converter-doc-id"),
  btnConverterUploadTrigger: document.getElementById("btn-converter-upload-trigger"),
  converterFileInput: document.getElementById("converter-file-input"),
  qualitySlider: document.getElementById("quality-slider"),
  sliderStopName: document.getElementById("slider-stop-name"),
  sliderDescription: document.getElementById("slider-description"),
  chkSplitSpreads: document.getElementById("chk-split-spreads"),
  chkMangaMode: document.getElementById("chk-manga-mode"),
  converterProgressArea: document.getElementById("converter-progress-area"),
  converterProgressBar: document.getElementById("converter-progress-bar"),
  converterProgressText: document.getElementById("converter-progress-text"),
  converterResultArea: document.getElementById("converter-result-area"),
  converterResultStats: document.getElementById("converter-result-stats"),
  btnConverterDownload: document.getElementById("btn-converter-download"),

  // Tasks elements
  btnTasksToggle: document.getElementById("btn-tasks-toggle"),
  tasksBadge: document.getElementById("tasks-badge"),
  tasksView: document.getElementById("tasks-view"),
  btnTasksBack: document.getElementById("btn-tasks-back"),
  tasksCountPill: document.getElementById("tasks-count-pill"),
  tasksList: document.getElementById("tasks-list"),
  btnTasksScanAll: document.getElementById("btn-tasks-scan-all"),
  taskFilterPills: document.querySelectorAll("[data-task-filter]"),

  // Settings elements
  libraryView: document.getElementById("library-view"),
  settingsView: document.getElementById("settings-view"),
  btnSettingsToggle: document.getElementById("btn-settings-toggle"),
  btnSettingsBack: document.getElementById("btn-settings-back"),
  settingsModal: document.getElementById("settings-view"),
  btnSettingsClose: document.getElementById("btn-settings-back"),
  settingsProvider: document.getElementById("settings-provider"),
  settingsHandwritingEngine: document.getElementById("settings-handwriting-engine"),
  settingsHandwritingEngineHint: document.getElementById("settings-handwriting-engine-hint"),
  settingsHandwritingLanguageGroup: document.getElementById("settings-handwriting-language-group"),
  settingsHandwritingLanguage: document.getElementById("settings-handwriting-language"),
  settingsModel: document.getElementById("settings-model"),
  btnRefreshModels: document.getElementById("btn-refresh-models"),
  settingsCustomModelGroup: document.getElementById("settings-custom-model-group"),
  settingsCustomModel: document.getElementById("settings-custom-model"),
  settingsModelHint: document.getElementById("settings-model-hint"),
  settingsApiKey: document.getElementById("settings-api-key"),
  btnToggleKeyVisibility: document.getElementById("btn-toggle-key-visibility"),
  settingsBaseUrlGroup: document.getElementById("settings-base-url-group"),
  settingsBaseUrl: document.getElementById("settings-base-url"),
  settingsKeyStatus: document.getElementById("settings-key-status"),
  settingsTestResult: document.getElementById("settings-test-result"),
  btnSettingsTest: document.getElementById("btn-settings-test"),
  btnSettingsSave: document.getElementById("btn-settings-save"),
  mcpHttpUrl: document.getElementById("mcp-http-url"),
  btnSettingsSyncTrigger: document.getElementById("btn-settings-sync-trigger"),
  btnSettingsSyncDrawerToggle: document.getElementById("btn-settings-sync-drawer-toggle"),
  btnSettingsLogout: document.getElementById("btn-settings-logout"),
  btnSettingsScanTasks: document.getElementById("btn-settings-scan-tasks"),
  settingsCloudStatusTitle: document.getElementById("settings-cloud-status-title"),
  settingsCloudStatusDesc: document.getElementById("settings-cloud-status-desc"),
  statTotalDocs: document.getElementById("stat-total-docs"),
  statNotebooks: document.getElementById("stat-notebooks"),
  statPdfs: document.getElementById("stat-pdfs"),
  statTasks: document.getElementById("stat-tasks"),

  // Delivery (News & Puzzles) elements
  deliveryNewspaperEnabled: document.getElementById("delivery-newspaper-enabled"),
  deliveryNewspaperTime: document.getElementById("delivery-newspaper-time"),
  deliveryNewspaperFolder: document.getElementById("delivery-newspaper-folder"),
  deliveryIncludeWeather: document.getElementById("delivery-include-weather"),
  deliveryWeatherLocation: document.getElementById("delivery-weather-location"),
  deliveryIncludeWikipedia: document.getElementById("delivery-include-wikipedia"),
  deliveryNewspaperArticlesPerFeed: document.getElementById("delivery-newspaper-articles-per-feed"),
  deliveryIncludeImages: document.getElementById("delivery-include-images"),
  deliveryNewspaperFullBody: document.getElementById("delivery-newspaper-full-body"),
  deliveryRssFeeds: document.getElementById("delivery-rss-feeds"),
  btnDeliveryNewspaperNow: document.getElementById("btn-delivery-newspaper-now"),
  deliveryNewspaperStatus: document.getElementById("delivery-newspaper-status"),
  deliveryPuzzlesEnabled: document.getElementById("delivery-puzzles-enabled"),
  deliveryPuzzlesTime: document.getElementById("delivery-puzzles-time"),
  deliveryPuzzlesFolder: document.getElementById("delivery-puzzles-folder"),
  deliveryIncludeQuick: document.getElementById("delivery-include-quick"),
  deliveryIncludeCryptic: document.getElementById("delivery-include-cryptic"),
  deliveryIncludeSudoku: document.getElementById("delivery-include-sudoku"),
  deliverySudokuDifficulty: document.getElementById("delivery-sudoku-difficulty"),
  btnDeliveryPuzzlesNow: document.getElementById("btn-delivery-puzzles-now"),
  deliveryPuzzlesStatus: document.getElementById("delivery-puzzles-status"),
  btnDeliverySave: document.getElementById("btn-delivery-save"),
  deliverySaveStatus: document.getElementById("delivery-save-status"),

  // RSS Feed Manager elements
  rssActiveList: document.getElementById("rss-active-list"),
  rssActiveCount: document.getElementById("rss-active-count"),
  rssPresetPicker: document.getElementById("rss-preset-picker"),
  btnRssResetDefaults: document.getElementById("btn-rss-reset-defaults"),
  btnToggleRawRss: document.getElementById("btn-toggle-raw-rss"),
  rssRawContainer: document.getElementById("rss-raw-container"),
  rssSearchInput: document.getElementById("rss-search-input"),
  btnRssSearch: document.getElementById("btn-rss-search"),
  rssSearchStatus: document.getElementById("rss-search-status"),
  rssCategoryPills: document.getElementById("rss-category-pills"),
  rssCatalogGrid: document.getElementById("rss-catalog-grid"),
  rssPreviewModal: document.getElementById("rss-preview-modal"),
  rssPreviewFeedTitle: document.getElementById("rss-preview-feed-title"),
  rssPreviewFeedDesc: document.getElementById("rss-preview-feed-desc"),
  rssPreviewFeedUrl: document.getElementById("rss-preview-feed-url"),
  rssPreviewArticlesList: document.getElementById("rss-preview-articles-list"),
  btnRssPreviewClose: document.getElementById("btn-rss-preview-close"),
  btnRssPreviewDismiss: document.getElementById("btn-rss-preview-dismiss"),
  btnRssPreviewAdd: document.getElementById("btn-rss-preview-add"),

  // New notebook & typed editor elements
  btnNewNotebook: document.getElementById("btn-new-notebook"),
  newNotebookModal: document.getElementById("new-notebook-modal"),
  btnNewNotebookClose: document.getElementById("btn-new-notebook-close"),
  btnNewNotebookCancel: document.getElementById("btn-new-notebook-cancel"),
  btnNewNotebookSubmit: document.getElementById("btn-new-notebook-submit"),
  newNotebookTitle: document.getElementById("new-notebook-title"),
  newNotebookParent: document.getElementById("new-notebook-parent"),
  newNotebookContent: document.getElementById("new-notebook-content"),
  btnImportFileTrigger: document.getElementById("btn-import-file-trigger"),
  mdFileInput: document.getElementById("md-file-input"),

  btnReaderTypeToggle: document.getElementById("btn-reader-type-toggle"),
  btnReaderConvertText: document.getElementById("btn-reader-convert-text"),
  readerTypingPane: document.getElementById("reader-typing-pane"),
  typingPaneTextarea: document.getElementById("typing-pane-textarea"),
  btnTypingDiscard: document.getElementById("btn-typing-discard"),
  btnTypingSave: document.getElementById("btn-typing-save"),

  // Handwriting conversion modal elements
  handwritingModal: document.getElementById("handwriting-modal"),
  handwritingModalSubtitle: document.getElementById("handwriting-modal-subtitle"),
  btnHandwritingClose: document.getElementById("btn-handwriting-close"),
  btnHwScopePage: document.getElementById("btn-hw-scope-page"),
  btnHwScopeAll: document.getElementById("btn-hw-scope-all"),
  handwritingLanguageSelect: document.getElementById("handwriting-language-select"),
  handwritingStatus: document.getElementById("handwriting-status"),
  handwritingError: document.getElementById("handwriting-error"),
  handwritingResultText: document.getElementById("handwriting-result-text"),
  btnHandwritingCopy: document.getElementById("btn-handwriting-copy"),
  btnHandwritingCancel: document.getElementById("btn-handwriting-cancel"),
  btnHandwritingSave: document.getElementById("btn-handwriting-save"),

  btnSyncTasksNotebook: document.getElementById("btn-sync-tasks-notebook"),
  taskQuickAddForm: document.getElementById("task-quick-add-form"),
  taskQuickInput: document.getElementById("task-quick-input"),
  btnTaskQuickAdd: document.getElementById("btn-task-quick-add"),

  // Mobile Action Tray elements
  mobileActionTray: document.getElementById("mobile-action-tray"),
  trayDocIcon: document.getElementById("tray-doc-icon"),
  trayDocTitle: document.getElementById("tray-doc-title"),
  trayDocMeta: document.getElementById("tray-doc-meta"),
  trayBtnOpen: document.getElementById("tray-btn-open"),
  trayBtnReadTab: document.getElementById("tray-btn-read-tab"),
  trayLabelOpen: document.getElementById("tray-label-open"),
  trayBtnType: document.getElementById("tray-btn-type"),
  trayBtnOptimize: document.getElementById("tray-btn-optimize"),
  trayBtnExport: document.getElementById("tray-btn-export"),
  trayBtnExclude: document.getElementById("tray-btn-exclude"),
  trayIconExclude: document.getElementById("tray-icon-exclude"),
  trayLabelExclude: document.getElementById("tray-label-exclude"),
  trayDescExclude: document.getElementById("tray-desc-exclude"),
  trayBtnNewSubfolder: document.getElementById("tray-btn-new-subfolder"),
  trayBtnMove: document.getElementById("tray-btn-move"),
  trayBtnSelect: document.getElementById("tray-btn-select"),
  trayBtnFavourite: document.getElementById("tray-btn-favourite"),
  trayIconFavourite: document.getElementById("tray-icon-favourite"),
  trayLabelFavourite: document.getElementById("tray-label-favourite"),
  trayDescFavourite: document.getElementById("tray-desc-favourite"),
  trayBtnRename: document.getElementById("tray-btn-rename"),
  trayBtnRestore: document.getElementById("tray-btn-restore"),
  trayBtnDelete: document.getElementById("tray-btn-delete"),
  trayBtnCancel: document.getElementById("tray-btn-cancel"),

  // Rename modal & Security settings elements
  renameDocModal: document.getElementById("rename-doc-modal"),
  renameModalTitle: document.getElementById("rename-modal-title"),
  btnRenameDocClose: document.getElementById("btn-rename-doc-close"),
  btnRenameDocCancel: document.getElementById("btn-rename-doc-cancel"),
  btnRenameDocSubmit: document.getElementById("btn-rename-doc-submit"),
  formRenameDoc: document.getElementById("form-rename-doc"),
  inputRenameDocName: document.getElementById("input-rename-doc-name"),
  renameDocError: document.getElementById("rename-doc-error"),

  securityTokenStatus: document.getElementById("security-token-status"),
  btnSecurityGenerateToken: document.getElementById("btn-security-generate-token"),
  btnSecurityClearToken: document.getElementById("btn-security-clear-token"),
  securityTokenReveal: document.getElementById("security-token-reveal"),
  securityTokenValue: document.getElementById("security-token-value"),
  btnSecurityCopyToken: document.getElementById("btn-security-copy-token"),
  btnSecurityDismissToken: document.getElementById("btn-security-dismiss-token"),

  // Folder management & bulk selection elements
  newFolderModal: document.getElementById("new-folder-modal"),
  newFolderModalTitle: document.getElementById("new-folder-modal-title"),
  btnNewFolderClose: document.getElementById("btn-new-folder-close"),
  btnNewFolderCancel: document.getElementById("btn-new-folder-cancel"),
  btnNewFolderSubmit: document.getElementById("btn-new-folder-submit"),
  formNewFolder: document.getElementById("form-new-folder"),
  inputNewFolderName: document.getElementById("input-new-folder-name"),
  selectNewFolderParent: document.getElementById("select-new-folder-parent"),
  newFolderLocationHint: document.getElementById("new-folder-location-hint"),
  newFolderError: document.getElementById("new-folder-error"),

  moveFolderModal: document.getElementById("move-folder-modal"),
  moveModalTitle: document.getElementById("move-modal-title"),
  btnMoveFolderClose: document.getElementById("btn-move-folder-close"),
  btnMoveFolderCancel: document.getElementById("btn-move-folder-cancel"),
  btnMoveFolderSubmit: document.getElementById("btn-move-folder-submit"),
  moveModalDocTitle: document.getElementById("move-modal-doc-title"),
  moveModalItemsPreview: document.getElementById("move-modal-items-preview"),
  moveModalWarning: document.getElementById("move-modal-warning"),
  moveRecentSection: document.getElementById("move-recent-section"),
  moveRecentChips: document.getElementById("move-recent-chips"),
  formQuickNewFolder: document.getElementById("form-quick-new-folder"),
  inputQuickNewFolder: document.getElementById("input-quick-new-folder"),
  btnQuickCreateFolder: document.getElementById("btn-quick-create-folder"),
  inputFolderSearch: document.getElementById("input-folder-search"),
  folderTreeContainer: document.getElementById("folder-tree-container"),

  bulkActionBar: document.getElementById("bulk-action-bar"),
  bulkSelectAll: document.getElementById("bulk-select-all"),
  bulkSelectedCount: document.getElementById("bulk-selected-count"),
  btnBulkSelectNotebooks: document.getElementById("btn-bulk-select-notebooks"),
  btnBulkMoveUp: document.getElementById("btn-bulk-move-up"),
  btnBulkMove: document.getElementById("btn-bulk-move"),
  btnBulkCancel: document.getElementById("btn-bulk-cancel"),
  bulkStatusLive: document.getElementById("bulk-status-live"),

  // Mobile Reader Options elements
  btnReaderTypeMobile: document.getElementById("btn-reader-type-mobile"),
  btnReaderMoreMobile: document.getElementById("btn-reader-more-mobile"),
  btnReaderFullscreenMobile: document.getElementById("btn-reader-fullscreen-mobile"),
  readerOptionsTray: document.getElementById("reader-options-tray"),
  trayReaderConvertText: document.getElementById("tray-reader-convert-text"),
  trayReaderFullscreen: document.getElementById("tray-reader-fullscreen"),
  trayReaderFullscreenLabel: document.getElementById("tray-reader-fullscreen-label"),
  trayReaderEpubLayout: document.getElementById("tray-reader-epub-layout"),
  trayReaderEpubLayoutLabel: document.getElementById("tray-reader-epub-layout-label"),
  trayReaderEpubFont: document.getElementById("tray-reader-epub-font"),
  trayReaderEpubFontDown: document.getElementById("tray-reader-epub-font-down"),
  trayReaderEpubFontUp: document.getElementById("tray-reader-epub-font-up"),
  trayReaderEpubFontLabel: document.getElementById("tray-reader-epub-font-label"),
  trayReaderDarkToggle: document.getElementById("tray-reader-dark-toggle"),
  trayReaderDarkLabel: document.getElementById("tray-reader-dark-label"),
  trayReaderFitToggle: document.getElementById("tray-reader-fit-toggle"),
  trayReaderFitLabel: document.getElementById("tray-reader-fit-label"),
  trayReaderTwoPageToggle: document.getElementById("tray-reader-two-page-toggle"),
  trayReaderTwoPageLabel: document.getElementById("tray-reader-two-page-label"),
  trayReaderBookmark: document.getElementById("tray-reader-bookmark"),
  trayReaderBookmarkLabel: document.getElementById("tray-reader-bookmark-label"),
  trayReaderRtl: document.getElementById("tray-reader-rtl"),
  trayReaderRtlLabel: document.getElementById("tray-reader-rtl-label"),
  trayReaderCover: document.getElementById("tray-reader-cover"),
  trayReaderCoverLabel: document.getElementById("tray-reader-cover-label"),
  trayReaderMove: document.getElementById("tray-reader-move"),
  trayReaderConvert: document.getElementById("tray-reader-convert"),
  trayReaderExclude: document.getElementById("tray-reader-exclude"),
  trayReaderExcludeLabel: document.getElementById("tray-reader-exclude-label"),
  trayReaderExport: document.getElementById("tray-reader-export"),
  trayReaderClose: document.getElementById("tray-reader-close"),

  // Quick Capture elements
  quickCaptureModal: document.getElementById("quick-capture-modal"),
  btnModalQcClose: document.getElementById("btn-modal-qc-close"),
  btnModalQcCancel: document.getElementById("btn-modal-qc-cancel"),
  btnModalQcSave: document.getElementById("btn-modal-qc-save"),
  qcInput: document.getElementById("qc-input"),
  qcModeTask: document.getElementById("qc-mode-task"),
  qcModeNote: document.getElementById("qc-mode-note"),
  qcNoteOptions: document.getElementById("qc-note-options"),
  qcNotebookTitle: document.getElementById("qc-notebook-title"),
};

// --- Accent Colour Management (Normal UI & Experimental Column Rules UI) ---
const ACCENT_PRESETS = {
  rose: {
    label: "Rose",
    dark: { accent: "#FF4D94", hover: "#FF6BA6", onAccent: "#0B0B0C" },
    light: { accent: "#E0006B", hover: "#C2005C", onAccent: "#FFFFFF" },
  },
  cobalt: {
    label: "Cobalt",
    dark: { accent: "#5B9BFF", hover: "#7CB0FF", onAccent: "#0B0B0C" },
    light: { accent: "#1D5CE6", hover: "#1649BD", onAccent: "#FFFFFF" },
  },
  emerald: {
    label: "Emerald",
    dark: { accent: "#34D399", hover: "#5EE2B0", onAccent: "#0B0B0C" },
    light: { accent: "#058A5E", hover: "#04714D", onAccent: "#FFFFFF" },
  },
  amber: {
    label: "Amber",
    dark: { accent: "#FBBF24", hover: "#FCCE52", onAccent: "#0B0B0C" },
    light: { accent: "#B86B00", hover: "#995800", onAccent: "#FFFFFF" },
  },
  violet: {
    label: "Violet",
    dark: { accent: "#A78BFA", hover: "#BCA6FC", onAccent: "#0B0B0C" },
    light: { accent: "#6D28D9", hover: "#5B21B6", onAccent: "#FFFFFF" },
  },
  coral: {
    label: "Coral",
    dark: { accent: "#FF785A", hover: "#FF937A", onAccent: "#0B0B0C" },
    light: { accent: "#D94126", hover: "#B8331C", onAccent: "#FFFFFF" },
  },
  teal: {
    label: "Teal",
    dark: { accent: "#2DD4BF", hover: "#5EEAD4", onAccent: "#0B0B0C" },
    light: { accent: "#0F766E", hover: "#115E59", onAccent: "#FFFFFF" },
  },
  mono: {
    label: "Ink",
    dark: { accent: "#F5F4EF", hover: "#FFFFFF", onAccent: "#121211" },
    light: { accent: "#181816", hover: "#000000", onAccent: "#FFFFFF" },
  },
};

function normalizeAccentHex(raw, fallback = "#FF4D94") {
  if (typeof raw !== "string") return fallback;
  const cleaned = raw.trim().replace(/^#/, "");
  if (/^[0-9a-fA-F]{6}$/.test(cleaned)) {
    return "#" + cleaned.toUpperCase();
  }
  if (/^[0-9a-fA-F]{3}$/.test(cleaned)) {
    return "#" + cleaned.split("").map((c) => c + c).join("").toUpperCase();
  }
  return fallback;
}

function hexToRgbChannels(hex) {
  const norm = normalizeAccentHex(hex).slice(1);
  return [
    parseInt(norm.slice(0, 2), 16),
    parseInt(norm.slice(2, 4), 16),
    parseInt(norm.slice(4, 6), 16),
  ];
}

function computeOnAccentColor(hex) {
  const [r, g, b] = hexToRgbChannels(hex).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  });
  const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  return luminance > 0.36 ? "#0B0B0C" : "#FFFFFF";
}

function shiftHexBrightness(hex, delta) {
  const [r, g, b] = hexToRgbChannels(hex);
  const clamp = (n) => Math.max(0, Math.min(255, Math.round(n)));
  const nr = clamp(r + delta);
  const ng = clamp(g + delta);
  const nb = clamp(b + delta);
  return "#" + [nr, ng, nb].map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase();
}

function resolveAccentTokens(presetId, customHex, isDark, isMacUi) {
  const validPreset = (presetId === "default" || presetId === "custom" || ACCENT_PRESETS[presetId])
    ? presetId
    : "default";
  const safeCustom = normalizeAccentHex(customHex, isDark ? "#FF4D94" : "#E0006B");

  let accent;
  let hover;
  let onAccent;
  let label;

  if (validPreset === "custom") {
    accent = safeCustom;
    hover = shiftHexBrightness(safeCustom, isDark ? 24 : -24);
    onAccent = computeOnAccentColor(safeCustom);
    label = safeCustom;
  } else {
    const effectiveKey = validPreset === "default" ? (isMacUi ? "rose" : "mono") : validPreset;
    const entry = ACCENT_PRESETS[effectiveKey] || ACCENT_PRESETS.mono;
    const tone = isDark ? entry.dark : entry.light;
    accent = tone.accent;
    hover = tone.hover;
    onAccent = tone.onAccent;
    label = validPreset === "default" ? "Default" : entry.label;
  }

  const [r, g, b] = hexToRgbChannels(accent);
  const dimAlpha = isDark ? 0.14 : 0.09;
  const ringAlpha = isDark ? 0.28 : 0.20;
  const previewMacAccent = validPreset === "default"
    ? (isDark ? ACCENT_PRESETS.rose.dark.accent : ACCENT_PRESETS.rose.light.accent)
    : accent;

  return {
    preset: validPreset,
    label,
    accent,
    hover,
    onAccent,
    dim: `rgba(${r}, ${g}, ${b}, ${dimAlpha})`,
    alpha: `rgba(${r}, ${g}, ${b}, ${ringAlpha})`,
    previewMacAccent,
    customHex: safeCustom,
  };
}

function applyAccentColor(presetId = state.accentPreset, customHex = state.customAccentHex, persist = true) {
  const isDark = (state.appTheme || "dark") === "dark";
  const isMacUi = document.documentElement.getAttribute("data-ui") === "mac";
  const tokens = resolveAccentTokens(presetId, customHex, isDark, isMacUi);

  state.accentPreset = tokens.preset;
  state.customAccentHex = tokens.customHex;

  if (persist) {
    try {
      localStorage.setItem("rmc_accent_preset", tokens.preset);
      localStorage.setItem("rmc_accent_custom", tokens.customHex);
    } catch (_) {}
  }

  const root = document.documentElement;
  root.setAttribute("data-accent", tokens.preset);
  root.style.setProperty("--accent", tokens.accent);
  root.style.setProperty("--accent-hover", tokens.hover);
  root.style.setProperty("--accent-dim", tokens.dim);
  root.style.setProperty("--accent-alpha", tokens.alpha);
  root.style.setProperty("--on-accent", tokens.onAccent);
  root.style.setProperty("--cr-on-accent", tokens.onAccent);
  root.style.setProperty("--preview-mac-accent", tokens.previewMacAccent);
  root.style.setProperty("--custom-swatch-color", tokens.customHex);

  const labelEl = document.getElementById("accent-active-label");
  if (labelEl) labelEl.textContent = tokens.label;

  const customInput = document.getElementById("accent-custom-input");
  if (customInput && customInput.value.toUpperCase() !== tokens.customHex) {
    customInput.value = tokens.customHex;
  }

  document.querySelectorAll("#accent-swatch-grid [data-accent-preset]").forEach((btn) => {
    const active = btn.getAttribute("data-accent-preset") === tokens.preset;
    btn.classList.toggle("active", active);
    if (btn.getAttribute("role") === "radio") {
      btn.setAttribute("aria-checked", active ? "true" : "false");
    }
  });
}

// --- Theme Management ---
function getEffectiveTheme(pref) {
  if (pref === "auto") {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return pref === "light" ? "light" : "dark";
}

function applyAppTheme(pref) {
  state.themePreference = pref;
  localStorage.setItem("rmc_theme_pref", pref);
  const effectiveTheme = getEffectiveTheme(pref);
  state.appTheme = effectiveTheme;
  document.documentElement.setAttribute("data-theme", effectiveTheme);
  localStorage.setItem("rmc_theme", effectiveTheme);
  applyAccentColor(state.accentPreset, state.customAccentHex, false);

  const isDark = effectiveTheme === "dark";
  document.querySelectorAll(".doc-card-thumb img[data-doc-id], .shelf-thumb img[data-doc-id]").forEach((img) => {
    const docId = img.getAttribute("data-doc-id");
    const docHash = img.getAttribute("data-doc-hash") || "";
    img.src = `/api/documents/${docId}/thumbnail?h=${encodeURIComponent(docHash)}&dark=${isDark}&v=5`;
  });

  if (el.themeChoiceAuto) el.themeChoiceAuto.checked = pref === "auto";
  if (el.themeChoiceDark) el.themeChoiceDark.checked = pref === "dark";
  if (el.themeChoiceLight) el.themeChoiceLight.checked = pref === "light";
  if (typeof renderMacPickUpBand === "function" && document.documentElement.getAttribute("data-ui") === "mac") {
    renderMacPickUpBand();
  }
}

if (window.matchMedia) {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (state.themePreference === "auto") {
      applyAppTheme("auto");
    }
  });
}

if (el.themeChoiceAuto) el.themeChoiceAuto.addEventListener("change", () => applyAppTheme("auto"));
if (el.themeChoiceDark) el.themeChoiceDark.addEventListener("change", () => applyAppTheme("dark"));
if (el.themeChoiceLight) el.themeChoiceLight.addEventListener("change", () => applyAppTheme("light"));

if (el.btnThemeToggle) {
  el.btnThemeToggle.addEventListener("click", () => {
    // Cycle auto -> dark -> light -> auto
    const next = state.themePreference === "auto" ? "dark" : (state.themePreference === "dark" ? "light" : "auto");
    applyAppTheme(next);
  });
}
applyAppTheme(state.themePreference);

// --- Reading & Gesture Preferences ---
function applyPageTurnMode(mode, persist = true) {
  if (mode !== "swipe" && mode !== "tap" && mode !== "both" && mode !== "scroll") {
    mode = "both";
  }
  const changed = state.pageTurnMode !== mode;
  state.pageTurnMode = mode;
  if (persist) {
    if (state.currentDoc) {
      state.currentDoc.page_turn_mode = mode;
      saveViewPrefs(state.currentDoc, { page_turn_mode: mode });
    } else localStorage.setItem("rmc_page_turn_mode", mode);
  }
  document.querySelectorAll(".file-reading-mode").forEach((select) => { select.value = mode; });
  if (el.turnModeSwipe) el.turnModeSwipe.checked = mode === "swipe";
  if (el.turnModeTap) el.turnModeTap.checked = mode === "tap";
  if (el.turnModeBoth) el.turnModeBoth.checked = mode === "both";
  const scrollOption = document.getElementById("turn-mode-scroll");
  if (scrollOption) scrollOption.checked = mode === "scroll";
  if (changed && persist && state.currentDoc) loadCurrentPage();
}

if (el.turnModeSwipe) el.turnModeSwipe.addEventListener("change", () => applyPageTurnMode("swipe"));
if (el.turnModeTap) el.turnModeTap.addEventListener("change", () => applyPageTurnMode("tap"));
if (el.turnModeBoth) el.turnModeBoth.addEventListener("change", () => applyPageTurnMode("both"));
document.getElementById("turn-mode-scroll")?.addEventListener("change", () => applyPageTurnMode("scroll"));
applyPageTurnMode(state.pageTurnMode);

// --- Sync Progress Drawer ---
function setSyncDrawer(open) {
  state.syncDrawerOpen = open;
  if (el.syncDrawer) el.syncDrawer.style.display = open ? "block" : "none";
}

if (el.btnSyncStatus) {
  el.btnSyncStatus.addEventListener("click", () => setSyncDrawer(!state.syncDrawerOpen));
}
if (el.btnSyncDrawerClose) {
  el.btnSyncDrawerClose.addEventListener("click", () => setSyncDrawer(false));
}

function formatBytes(bytes) {
  if (!bytes || bytes === 0) return "0 MB";
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) {
    return `${(mb / 1024).toFixed(2)} GB`;
  }
  return `${mb.toFixed(1)} MB`;
}

function renderSyncProgress(sync) {
  const p = sync.progress || {};
  const isSyncing = sync.status === "syncing" || p.is_syncing;

  if (el.syncDrawerStage) el.syncDrawerStage.textContent = p.stage || sync.status || "idle";

  if (isSyncing) {
    const total = p.total_docs || 0;
    const current = p.current_doc_idx || 0;
    const pct = total > 0 ? Math.round((current / total) * 100) : 0;

    if (el.syncProgressBar) el.syncProgressBar.style.width = `${pct}%`;
    if (el.syncProgressText) el.syncProgressText.textContent = total > 0 ? `${current} of ${total} items (${pct}%)` : "Checking cloud...";
    if (el.syncBytesText) el.syncBytesText.textContent = `Transferred: ${formatBytes(p.bytes_downloaded)}`;

    if (p.current_file || p.current_doc_name) {
      if (el.syncActiveFile) {
        el.syncActiveFile.style.display = "block";
        el.syncActiveFile.textContent = `Syncing: ${p.current_doc_name || ""} ${p.current_file ? `(${p.current_file})` : ""}`;
      }
    } else {
      if (el.syncActiveFile) el.syncActiveFile.style.display = "none";
    }
  } else {
    if (el.syncProgressBar) el.syncProgressBar.style.width = "100%";
    if (el.syncProgressText) el.syncProgressText.textContent = `Completed (Gen ${sync.last_generation})`;
    if (el.syncBytesText) el.syncBytesText.textContent = `Transferred: ${formatBytes(p.bytes_downloaded)}`;
    if (el.syncActiveFile) el.syncActiveFile.style.display = "none";
  }

  if (el.syncUpdatedCounter) el.syncUpdatedCounter.textContent = `${p.docs_updated || 0} items updated`;

  // Render recent activity feed
  const activity = p.recent_activity || [];
  if (el.syncActivityList) {
    if (activity.length === 0) {
      el.syncActivityList.innerHTML = `<div class="sync-empty-log">No sync events in this session</div>`;
    } else {
      el.syncActivityList.innerHTML = activity
        .slice(0, 15)
        .map((item) => {
          const timeStr = new Date(item.timestamp * 1000).toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          });
          const pageText = item.pages > 0 ? `(${item.pages} p)` : "";
          return `
            <div class="sync-activity-item">
              <span class="item-name" title="${escapeHtml(item.name)}">✓ ${escapeHtml(item.name)} ${pageText}</span>
              <span class="item-meta">${timeStr}</span>
            </div>
          `;
        })
        .join("");
    }
  }
}

// --- Status & Polling ---
let pollTimer = null;
let lastSeenRootHash = "";

async function fetchStatus() {
  try {
    const res = await fetch("/api/status");
    if (!res.ok) return;
    const data = await res.json();
    const sync = data.sync;
    const isDemo = Boolean(data.demo_mode || sync.demo_mode);
    if (typeof updateDemoModeUi === "function") updateDemoModeUi(isDemo);

    if (isDemo) {
      if (el.authBanner) el.authBanner.style.display = "none";
      if (el.btnAuthOpen) el.btnAuthOpen.style.display = "none";
      if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot synced";
      if (el.btnSyncStatus) {
        el.btnSyncStatus.classList.remove("is-syncing");
        el.btnSyncStatus.title = "Demo Mode active — cloud sync paused (manage in Settings)";
      }
    } else if (!sync.is_authenticated) {
      if (el.authBanner) el.authBanner.style.display = "flex";
      if (el.btnAuthOpen) el.btnAuthOpen.style.display = "inline-flex";
      if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot unauth";
      if (el.btnSyncStatus) {
        el.btnSyncStatus.classList.remove("is-syncing");
        el.btnSyncStatus.title = "Not connected to reMarkable Cloud (Click to view logs)";
      }
    } else {
      if (el.authBanner) el.authBanner.style.display = "none";
      if (el.btnAuthOpen) el.btnAuthOpen.style.display = "none";
      if (sync.status === "syncing") {
        const p = sync.progress || {};
        const pct = p.total_docs > 0 ? Math.round((p.current_doc_idx / p.total_docs) * 100) : 0;
        if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot syncing";
        if (el.btnSyncStatus) {
          el.btnSyncStatus.classList.add("is-syncing");
          el.btnSyncStatus.title = `Syncing with reMarkable Cloud (${pct}%) - Click for logs`;
        }
      } else if (sync.status === "error") {
        if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot error";
        if (el.btnSyncStatus) {
          el.btnSyncStatus.classList.remove("is-syncing");
          el.btnSyncStatus.title = "Sync Error (Click to view logs)";
        }
      } else {
        if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot synced";
        if (el.btnSyncStatus) {
          el.btnSyncStatus.classList.remove("is-syncing");
          el.btnSyncStatus.title = `Synced with reMarkable Cloud (Gen ${sync.last_generation}) - Click for logs`;
        }
      }
    }

    renderSyncProgress(sync);

    // Background syncs (tablet edits, scheduled pulls) change the cloud root: reload the open folder.
    if (sync.status !== "syncing" && sync.last_root_hash) {
      if (lastSeenRootHash && sync.last_root_hash !== lastSeenRootHash) fetchDocuments();
      lastSeenRootHash = sync.last_root_hash;
    }

    // Dynamic poll interval: poll faster when active
    const nextInterval = sync.status === "syncing" ? 1500 : 7000;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(fetchStatus, nextInterval);
  } catch (e) {
    console.debug("Status check error", e);
    clearTimeout(pollTimer);
    pollTimer = setTimeout(fetchStatus, 7000);
  }
}

// --- Sync Trigger ---
if (el.btnSyncNow) {
  el.btnSyncNow.addEventListener("click", async () => {
    el.btnSyncNow.disabled = true;
    if (el.syncStatusDot) el.syncStatusDot.className = "sync-status-dot syncing";
    if (el.btnSyncStatus) el.btnSyncStatus.classList.add("is-syncing");
    setSyncDrawer(true);
    try {
      await fetch("/api/sync/trigger", { method: "POST" });
      await fetchDocuments();
    } catch (e) {
      console.error("Sync error", e);
    } finally {
      el.btnSyncNow.disabled = false;
      await fetchStatus();
    }
  });
}

// --- Auth Modal ---
function openAuthModal() {
  el.authCodeInput.value = "";
  el.authError.style.display = "none";
  el.authModal.style.display = "flex";
  el.authCodeInput.focus();
}

function closeAuthModal() {
  el.authModal.style.display = "none";
}

el.btnAuthOpen.addEventListener("click", openAuthModal);
el.btnBannerConnect.addEventListener("click", openAuthModal);
el.btnAuthCancel.addEventListener("click", closeAuthModal);

el.btnAuthSubmit.addEventListener("click", async () => {
  const code = el.authCodeInput.value.trim().toLowerCase();
  if (code.length !== 8) {
    el.authError.textContent = "Code must be exactly 8 characters.";
    el.authError.style.display = "block";
    return;
  }

  el.btnAuthSubmit.disabled = true;
  el.btnAuthSubmit.textContent = "Connecting...";
  try {
    const res = await fetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });

    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || "Authentication failed");
    }

    closeAuthModal();
    await fetchStatus();
    await fetchDocuments();
  } catch (e) {
    el.authError.textContent = e.message;
    el.authError.style.display = "block";
  } finally {
    el.btnAuthSubmit.disabled = false;
    el.btnAuthSubmit.textContent = "Pair Device";
  }
});

// --- Breadcrumbs & Navigation ---
function renderBreadcrumbs() {
  el.breadcrumbs.innerHTML = "";
  const isDesktop = !window.matchMedia("(pointer: coarse)").matches && window.innerWidth > 768;

  state.folderPath.forEach((item, index) => {
    if (index > 0) {
      const sep = document.createElement("span");
      sep.textContent = "›";
      sep.style.color = "var(--text-muted)";
      el.breadcrumbs.appendChild(sep);
    }
    const a = document.createElement("a");
    a.href = "#";
    a.textContent = item.name;
    a.addEventListener("click", (e) => {
      e.preventDefault();
      navigateToFolder(item.id, index);
    });

    // Desktop Drag and drop target for parent/ancestor breadcrumbs
    if (isDesktop && index < state.folderPath.length - 1) {
      a.setAttribute("title", `Drop items here to move into "${item.name}"`);
      a.addEventListener("dragover", (e) => {
        e.preventDefault();
        e.stopPropagation();
        e.dataTransfer.dropEffect = "move";
        a.classList.add("breadcrumb-drop-target");
      });
      a.addEventListener("dragleave", (e) => {
        if (!a.contains(e.relatedTarget)) {
          a.classList.remove("breadcrumb-drop-target");
        }
      });
      a.addEventListener("drop", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        a.classList.remove("breadcrumb-drop-target");
        const dragged = state.draggedDocs && state.draggedDocs.length > 0
          ? state.draggedDocs
          : (state.draggedDoc ? [state.draggedDoc] : []);
        if (dragged.length > 0) {
          const validDragged = dragged.filter((d) => d.id !== item.id);
          if (validDragged.length === 1) {
            await moveItemToFolder(validDragged[0].id, validDragged[0].visible_name || validDragged[0].name, item.id, item.name);
          } else if (validDragged.length > 1) {
            await executeBulkMove(validDragged, item.id, item.name);
          }
        } else if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
          await uploadExternalFiles(e.dataTransfer.files, item.id, item.name);
        }
      });
    }

    el.breadcrumbs.appendChild(a);
  });
}

async function navigateToFolder(folderId, pathIndex = null) {
  if (state.currentFolder !== folderId) {
    exitSelectionMode(false);
  }
  if (state.currentFilter === "favourites" || state.currentFilter === "trash") {
    state.currentFilter = "";
    el.filterTabs.forEach((t) => t.classList.toggle("active", (t.getAttribute("data-type") || "") === ""));
  }
  state.currentFolder = folderId;
  if (pathIndex !== null) {
    state.folderPath = state.folderPath.slice(0, pathIndex + 1);
  }
  renderBreadcrumbs();
  updateFolderExclusionButton();
  fetchDocuments();
}

el.brandHome.addEventListener("click", (e) => {
  if (!isPlainLinkClick(e)) return;
  e.preventDefault();
  if (state.currentDoc) closeReader(false);
  navigateToView("library");
  navigateToFolder("", 0);
});

// --- Folder Options & Exclusion Controller ---
async function updateFolderExclusionButton() {
  if (!state.currentFolder) {
    if (el.folderOptionsContainer) el.folderOptionsContainer.style.display = "none";
    return;
  }

  if (el.folderOptionsContainer) el.folderOptionsContainer.style.display = "inline-block";

  try {
    const res = await fetch(`/api/documents/${state.currentFolder}`);
    if (!res.ok) return;
    const folder = await res.json();
    const isExcluded = folder.exclude_from_search || folder.effective_exclude;

    if (el.menuFolderExclude) {
      el.menuFolderExclude.innerHTML = `
        ${isExcluded ? ICONS.check : ICONS.exclude}
        <span>${isExcluded ? "Include Folder in Search & Tasks" : "Exclude Folder from Search & Tasks"}</span>
      `;
    }
  } catch (e) {
    console.debug("Failed to check folder state", e);
  }
}

if (el.btnFolderOptions) {
  el.btnFolderOptions.addEventListener("click", (e) => {
    e.stopPropagation();
    const isOpen = el.folderOptionsMenu.style.display === "flex" || el.folderOptionsMenu.style.display === "block";
    el.folderOptionsMenu.style.display = isOpen ? "none" : "flex";
    if (!isOpen) positionDropdownInViewport(el.folderOptionsMenu);
  });
}

if (el.menuFolderExclude) {
  el.menuFolderExclude.addEventListener("click", async () => {
    if (!state.currentFolder) return;
    if (el.folderOptionsMenu) el.folderOptionsMenu.style.display = "none";
    try {
      await fetch(`/api/documents/${state.currentFolder}/indexing-toggle`, { method: "POST" });
      await updateFolderExclusionButton();
      await fetchDocuments();
    } catch (e) {
      console.error("Failed to toggle folder exclusion", e);
    }
  });
}

if (el.menuFolderNewSubfolder) {
  el.menuFolderNewSubfolder.addEventListener("click", () => {
    if (el.folderOptionsMenu) el.folderOptionsMenu.style.display = "none";
    const currentItem = state.folderPath.length > 0 ? state.folderPath[state.folderPath.length - 1] : null;
    openNewFolderModal(state.currentFolder ? { id: state.currentFolder, name: currentItem?.name || "" } : null);
  });
}

if (el.menuFolderMove) {
  el.menuFolderMove.addEventListener("click", async () => {
    if (!state.currentFolder) return;
    if (el.folderOptionsMenu) el.folderOptionsMenu.style.display = "none";
    try {
      const res = await fetch(`/api/documents/${state.currentFolder}`);
      if (!res.ok) return;
      const folder = await res.json();
      openMoveFolderModal(folder);
    } catch (e) {
      console.error("Failed to open move dialog for current folder", e);
    }
  });
}

function formatModifiedDate(ts) {
  if (!ts) return "";
  const num = Number(ts);
  const d = isNaN(num) ? new Date(ts) : new Date(num > 1e11 ? num : num * 1000);
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  const diffDays = Math.floor((now - d) / (1000 * 60 * 60 * 24));
  if (diffDays === 0) {
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } else if (diffDays === 1) {
    return "Yesterday";
  } else if (diffDays < 7) {
    return `${diffDays}d ago`;
  } else {
    return d.toLocaleDateString([], { month: "short", day: "numeric" });
  }
}

// --- Document Listing & View Modes ---
function setViewMode(mode) {
  state.viewMode = mode;
  localStorage.setItem("rmc_view_mode", mode);
  if (el.btnViewGrid) el.btnViewGrid.classList.toggle("active", mode === "grid");
  if (el.btnViewList) el.btnViewList.classList.toggle("active", mode === "list");
  if (el.docGrid) {
    el.docGrid.className = mode === "grid" ? "doc-grid" : "doc-list";
  }
  renderDocumentGrid(state.currentRenderedDocs || []);
}

if (el.btnViewGrid) el.btnViewGrid.addEventListener("click", () => setViewMode("grid"));
if (el.btnViewList) el.btnViewList.addEventListener("click", () => setViewMode("list"));

async function fetchDocuments() {
  try {
    const url = new URL("/api/documents", window.location.origin);
    if (state.currentFilter === "trash") {
      url.searchParams.set("parent_id", "trash");
    } else if (state.currentFilter === "favourites") {
      url.searchParams.set("pinned", "true");
      url.searchParams.set("all", "true");
    } else {
      url.searchParams.set("parent_id", state.currentFolder);
      if (state.currentFilter && state.currentFilter !== "excluded") {
        url.searchParams.set("file_type", state.currentFilter);
      }
    }

    const res = await fetch(url);
    if (!res.ok) return;
    let docs = await res.json();

    // Cache items for command palette search
    if (state.currentFolder === "" && (!state.currentFilter || state.currentFilter === "all")) {
      state.allDocs = docs;
    } else if (state.allDocs.length === 0) {
      // Lazy fetch all documents for command palette
      fetch("/api/documents").then(r => r.json()).then(all => { state.allDocs = all; }).catch(() => {});
    }

    // Filter by excluded if that tab is active
    if (state.currentFilter === "excluded") {
      docs = docs.filter((d) => d.exclude_from_search);
    }

    // Sort documents (folders stay first for natural navigation)
    docs.sort((a, b) => {
      const isFolderA = a.type === "CollectionType";
      const isFolderB = b.type === "CollectionType";
      if (isFolderA !== isFolderB) {
        return isFolderA ? -1 : 1;
      }

      // Always keep the Tasks notebook pinned to the top of notebooks on the main page
      if (state.currentFolder === "" && state.currentFilter !== "trash") {
        const isTasksA = (a.visible_name || "").trim().toLowerCase() === "tasks";
        const isTasksB = (b.visible_name || "").trim().toLowerCase() === "tasks";
        if (isTasksA !== isTasksB) {
          return isTasksA ? -1 : 1;
        }
      }

      switch (state.currentSort) {
        case "name-asc":
          return (a.visible_name || "").localeCompare(b.visible_name || "");
        case "name-desc":
          return (b.visible_name || "").localeCompare(a.visible_name || "");
        case "pages-desc":
          return (b.page_count || 0) - (a.page_count || 0);
        case "modified-asc":
          return (a.last_modified || "").localeCompare(b.last_modified || "");
        case "modified-desc":
        default:
          return (b.last_modified || "").localeCompare(a.last_modified || "");
      }
    });

    state.currentRenderedDocs = docs;
    renderDocumentGrid(docs);
    renderContinueShelf();
    renderFavouritesShelf();
    if (typeof renderMacWorkspace === "function") renderMacWorkspace();
  } catch (e) {
    console.error("Failed to load documents", e);
  }
}

// "Continue Reading": recently opened books and comics with how far through you are.
// Shown on the library's home view only.
async function renderContinueShelf() {
  const shelf = document.getElementById("continue-shelf");
  const row = document.getElementById("continue-shelf-row");
  if (!shelf || !row) return;
  const onHome = state.currentFolder === "" && (!state.currentFilter || state.currentFilter === "all") && !el.searchInput?.value.trim();
  if (!onHome) {
    shelf.hidden = true;
    return;
  }
  let books = [];
  try {
    const res = await fetch("/api/documents/continue-reading?limit=12");
    if (res.ok) books = (await res.json()).documents || [];
  } catch (_) {}
  shelf.hidden = books.length === 0;
  const isDark = state.appTheme === "dark";
  row.innerHTML = books
    .map((d) => {
      const total = Math.max(d.page_count || 1, 1);
      const page = Math.min((d.last_opened_page || 0) + 1, total);
      const pct = Math.round((page / total) * 100);
      return `<button class="shelf-card" data-doc-id="${escapeHtml(d.id)}" title="${escapeHtml(d.visible_name)}">
        <span class="shelf-thumb"><img data-doc-id="${escapeHtml(d.id)}" data-doc-hash="${escapeHtml(d.doc_hash || "")}" loading="lazy" alt=""
          src="/api/documents/${encodeURIComponent(d.id)}/thumbnail?h=${encodeURIComponent(d.doc_hash || "")}&dark=${isDark}&v=5"></span>
        <span class="shelf-name">${escapeHtml(d.visible_name)}</span>
        <span class="shelf-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-label="${pct}% read"><span style="width:${pct}%"></span></span>
        <span class="shelf-meta">Page ${page} of ${total}</span>
      </button>`;
    })
    .join("");
}

document.getElementById("continue-shelf-row")?.addEventListener("click", (e) => {
  const card = e.target.closest(".shelf-card");
  if (card) openReader(card.dataset.docId);
});

// "Favourites": pinned documents and folders across the library, shown on Home when any exist.
async function renderFavouritesShelf() {
  const shelf = document.getElementById("favourites-shelf");
  const row = document.getElementById("favourites-shelf-row");
  if (!shelf || !row) return;
  const onHome = state.currentFolder === "" && (!state.currentFilter || state.currentFilter === "all") && !el.searchInput?.value.trim();
  if (!onHome) {
    shelf.hidden = true;
    return;
  }
  let favs = [];
  try {
    const res = await fetch("/api/documents?pinned=true&all=true");
    if (res.ok) favs = await res.json();
  } catch (_) {}
  shelf.hidden = favs.length === 0;
  const isDark = state.appTheme === "dark";
  row.innerHTML = favs
    .slice(0, 12)
    .map((d) => {
      const isFolder = d.type === "CollectionType";
      const thumbHtml = isFolder
        ? `<span class="shelf-thumb shelf-thumb-folder">${ICONS.folder}</span>`
        : `<span class="shelf-thumb"><img data-doc-id="${escapeHtml(d.id)}" data-doc-hash="${escapeHtml(d.doc_hash || "")}" loading="lazy" alt=""
          src="/api/documents/${encodeURIComponent(d.id)}/thumbnail?h=${encodeURIComponent(d.doc_hash || "")}&dark=${isDark}&v=5"></span>`;
      const meta = isFolder ? "Folder" : `${d.page_count || 0} ${(d.page_count || 0) === 1 ? "page" : "pages"}`;
      return `<button class="shelf-card" data-doc-id="${escapeHtml(d.id)}" data-doc-type="${escapeHtml(d.type || "")}" data-doc-name="${escapeHtml(d.visible_name || "")}" title="${escapeHtml(d.visible_name)}">
        ${thumbHtml}
        <span class="shelf-name">${escapeHtml(d.visible_name)}</span>
        <span class="shelf-meta">${meta}</span>
      </button>`;
    })
    .join("");
}

document.getElementById("favourites-shelf-row")?.addEventListener("click", (e) => {
  const card = e.target.closest(".shelf-card");
  if (!card) return;
  if (card.dataset.docType === "CollectionType") {
    state.folderPath = [{ id: "", name: "Home" }, { id: card.dataset.docId, name: card.dataset.docName || "Folder" }];
    navigateToFolder(card.dataset.docId);
  } else {
    openReader(card.dataset.docId);
  }
});

function renderDocumentGrid(docs) {
  if (!el.docGrid) return;
  el.docGrid.innerHTML = "";
  el.docGrid.className = state.viewMode === "list" ? "doc-list" : "doc-grid";

  // Prune any selected IDs that are no longer in the visible view
  const visibleIds = new Set(docs.map((d) => d.id));
  for (const sid of Array.from(state.selectedDocIds)) {
    if (!visibleIds.has(sid)) state.selectedDocIds.delete(sid);
  }

  if (docs.length === 0) {
    const emptyTitle = state.currentFilter === "trash"
      ? "Trash is empty"
      : state.currentFilter === "favourites"
        ? "No favourites yet"
        : "No documents in this view";
    const emptyDesc = state.currentFilter === "trash"
      ? "Deleted documents and folders appear here and can be restored."
      : state.currentFilter === "favourites"
        ? "Star any document or folder from its menu to pin it here."
        : "Items synced from your reMarkable tablet will appear here.";
    el.docGrid.innerHTML = `
      <div style="grid-column: 1/-1; text-align: center; padding: 4rem 1rem; color: var(--text-muted);">
        <p style="font-size: 1.1rem; margin-bottom: 0.5rem;">${emptyTitle}</p>
        <p style="font-size: 0.85rem;">${emptyDesc}</p>
      </div>
    `;
    updateSelectionUI();
    return;
  }

  // Grid view keeps folders in their own compact row above the portrait cards.
  let folderRow = null;
  docs.forEach((doc) => {
    const isFolder = doc.type === "CollectionType";
    const isExcluded = Boolean(doc.exclude_from_search || doc.effective_exclude);
    const isTrashed = state.currentFilter === "trash" || doc.parent_id === "trash" || Boolean(doc.deleted);
    const isPinned = Boolean(doc.pinned);
    const isSelected = state.selectedDocIds.has(doc.id);
    const badgeText = isFolder ? "Folder" : (doc.file_type || "Note").toUpperCase();
    const pageText = isFolder ? "" : `${doc.page_count} ${doc.page_count === 1 ? 'page' : 'pages'}`;
    const weightSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 7a3 3 0 0 1 6 0"></path><path d="M6 10h12l1.5 10a2 2 0 0 1-2 2H6.5a2 2 0 0 1-2-2L6 10z"></path><line x1="12" y1="13" x2="12" y2="16"></line><circle cx="12" cy="18.5" r="0.75" fill="currentColor"></circle></svg>`;
    const optimizeBadge = doc.needs_optimization && !isTrashed ? `<span class="doc-badge doc-badge-optimize" title="Heavy file (>30MB or >150 pages). Optimize for reMarkable.">${weightSvg}</span>` : "";
    const favBadge = isPinned && !isTrashed ? `<span class="doc-fav-indicator" title="Favourite" aria-label="Favourite">${ICONS.starFilled}</span>` : "";
    const restoreBtnHtml = isTrashed ? `<button type="button" class="btn btn-sm btn-restore-inline">${ICONS.restore}<span>Restore</span></button>` : "";

    const element = document.createElement("div");
    element.dataset.docId = doc.id;

    const selectControlHtml = isTrashed ? "" : `
      <label class="doc-select-hit" title="Select ${escapeHtml(doc.visible_name)}">
        <input type="checkbox" class="doc-select-checkbox" ${isSelected ? "checked" : ""} aria-label="Select ${escapeHtml(doc.visible_name)}">
      </label>
    `;

    const menuHtml = isTrashed
      ? `
      <div class="card-menu-wrapper">
        <button class="btn-card-menu" title="Options" aria-label="Options">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="12" cy="12" r="1.5"></circle>
            <circle cx="12" cy="5" r="1.5"></circle>
            <circle cx="12" cy="19" r="1.5"></circle>
          </svg>
        </button>
        <div class="card-menu-dropdown" style="display: none;">
          <button class="menu-item menu-item-restore">${ICONS.restore}<span>Restore from Trash</span></button>
          <button class="menu-item menu-item-copy-id">${ICONS.copy}<span>Copy ID</span></button>
        </div>
      </div>
      `
      : `
      <div class="card-menu-wrapper">
        <button class="btn-card-menu" title="Options" aria-label="Options">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="12" cy="12" r="1.5"></circle>
            <circle cx="12" cy="5" r="1.5"></circle>
            <circle cx="12" cy="19" r="1.5"></circle>
          </svg>
        </button>
        <div class="card-menu-dropdown" style="display: none;">
          <div class="menu-status-badge ${isExcluded ? 'status-excluded' : 'status-indexed'}">
            <span class="status-indicator"></span>
            <span>Status: ${isExcluded ? 'Excluded' : 'Indexed'}</span>
          </div>
          <button class="menu-item menu-item-open">
            ${isFolder ? ICONS.folder : ICONS.open}
            <span>${isFolder ? 'Open Folder' : 'Open & Read'}</span>
          </button>
          ${!isFolder ? `<a href="/?read=${doc.id}" target="_blank" rel="noopener" class="menu-item menu-item-read-tab" style="text-decoration: none; color: inherit;">${ICONS.readTab}<span>Read in New Tab</span></a>` : ""}
          <button class="menu-item menu-item-favourite">
            ${isPinned ? ICONS.starFilled : ICONS.star}
            <span>${isPinned ? 'Remove from Favourites' : 'Add to Favourites'}</span>
          </button>
          <button class="menu-item menu-item-rename">${ICONS.rename}<span>Rename...</span></button>
          ${isFolder ? `<button class="menu-item menu-item-new-subfolder">${ICONS.folder}<span>New Subfolder...</span></button>` : ""}
          <button class="menu-item menu-item-move">${ICONS.move}<span>Move to Folder...</span></button>
          <button class="menu-item menu-item-select">${ICONS.check}<span>Select Multiple...</span></button>
          ${!isFolder ? `<button class="menu-item menu-item-optimize">${ICONS.optimize}<span>Optimize for reMarkable</span></button>` : ""}
          <button class="menu-item menu-item-exclude">
            ${isExcluded ? ICONS.check : ICONS.exclude}
            <span>${isExcluded ? 'Include in Search & Tasks' : 'Exclude from Search & Tasks'}</span>
          </button>
          ${isFolder ? `<a href="/api/documents/${doc.id}/export/zip" download class="menu-item menu-item-export" style="text-decoration: none; color: inherit;">${ICONS.download}<span>Download Folder (ZIP)</span></a>` : `<a href="/api/documents/${doc.id}/export/pdf?dark=${state.appTheme === 'dark'}" download class="menu-item menu-item-export" style="text-decoration: none; color: inherit;">${ICONS.download}<span>Download PDF</span></a>`}
          <button class="menu-item menu-item-copy-id">${ICONS.copy}<span>Copy ID</span></button>
          <button class="menu-item menu-item-delete" style="color: var(--danger);">${ICONS.delete}<span>Delete</span></button>
        </div>
      </div>
    `;

    if (state.viewMode === "list") {
      element.className = `${isFolder ? "doc-list-item doc-list-folder" : "doc-list-item"}${isSelected ? " is-selected" : ""}`;
      let listIcon = "";
      if (isFolder) {
        listIcon = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg>`;
      } else if (doc.file_type === "pdf") {
        listIcon = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="9" y1="15" x2="15" y2="15"></line></svg>`;
      } else if (doc.file_type === "epub") {
        listIcon = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"></path><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"></path></svg>`;
      } else {
        listIcon = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"></path><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"></path><line x1="8" y1="7" x2="16" y2="7"></line><line x1="8" y1="11" x2="14" y2="11"></line></svg>`;
      }

      element.innerHTML = `
        ${selectControlHtml}
        <div class="doc-list-icon">${listIcon}</div>
        <div class="doc-list-title-col">
          <div class="doc-list-title" title="${escapeHtml(doc.visible_name)}">${escapeHtml(doc.visible_name)} ${favBadge}</div>
        </div>
        <div class="doc-list-meta-col">
          <span class="doc-badge">${badgeText}</span>
          ${optimizeBadge}
          <span>${pageText}</span>
          <span class="doc-list-date">${formatModifiedDate(doc.last_modified)}</span>
          ${restoreBtnHtml}
          ${menuHtml}
        </div>
      `;
    } else {
      element.className = `${isFolder ? "doc-card doc-card-folder" : "doc-card"}${isSelected ? " is-selected" : ""}`;
      if (isFolder) {
        element.innerHTML = `
          ${selectControlHtml}
          <svg class="folder-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
          </svg>
          <div class="doc-card-title" title="${escapeHtml(doc.visible_name)}">${escapeHtml(doc.visible_name)} ${favBadge}</div>
          ${restoreBtnHtml}
          ${menuHtml}
        `;
      } else {
        const isDark = state.appTheme === "dark";
        const thumbUrl = `/api/documents/${doc.id}/thumbnail?h=${encodeURIComponent(doc.doc_hash || "")}&dark=${isDark}&v=5`;
        element.innerHTML = `
          ${selectControlHtml}
          <div class="doc-card-thumb"><img src="${thumbUrl}" data-doc-id="${escapeHtml(doc.id)}" data-doc-hash="${escapeHtml(doc.doc_hash || "")}" alt="${escapeHtml(doc.visible_name)} preview" loading="lazy" width="320" height="426"></div>
          <div class="doc-card-body">
            <div class="card-header-row">
              <div class="doc-card-title" title="${escapeHtml(doc.visible_name)}">${escapeHtml(doc.visible_name)}</div>
              ${favBadge}
              ${menuHtml}
            </div>
            <div class="doc-card-meta">
              <span class="doc-badge">${badgeText}</span>
              ${optimizeBadge}
              <span>${pageText}</span>
            </div>
            ${restoreBtnHtml}
          </div>
        `;
      }
    }

    // Selection checkbox handler (works inside or outside selection mode, supports Shift+Click range)
    const selectHit = element.querySelector(".doc-select-hit");
    const selectCheckbox = element.querySelector(".doc-select-checkbox");
    if (selectHit && selectCheckbox) {
      selectHit.addEventListener("click", (e) => {
        e.stopPropagation();
        if (e.target !== selectCheckbox) {
          e.preventDefault();
          toggleDocSelection(doc.id, { shiftKey: e.shiftKey });
        }
      });
      selectCheckbox.addEventListener("click", (e) => {
        e.stopPropagation();
        toggleDocSelection(doc.id, { shiftKey: e.shiftKey, forceChecked: selectCheckbox.checked });
      });
    }

    // Desktop Drag & Drop file and folder management (strictly ignored on mobile/touch)
    const isDesktop = !window.matchMedia("(pointer: coarse)").matches && window.innerWidth > 768;
    if (isDesktop) {
      element.setAttribute("draggable", "true");

      element.addEventListener("dragstart", (e) => {
        if (e.target.closest(".card-menu-wrapper") || e.target.closest(".btn-card-menu") || e.target.closest(".doc-select-hit")) {
          e.preventDefault();
          return;
        }
        const dragList = state.selectedDocIds.has(doc.id) && state.selectedDocIds.size > 1
          ? getSelectedDocs()
          : [doc];
        state.draggedDocs = dragList;
        state.draggedDoc = {
          id: doc.id,
          name: doc.visible_name,
          visible_name: doc.visible_name,
          type: doc.type,
          parent_id: doc.parent_id || state.currentFolder || ""
        };
        element.classList.add("is-dragging");
        e.dataTransfer.setData("application/x-rmcompanion-doc", dragList.map((d) => d.id).join(","));
        e.dataTransfer.setData("text/plain", dragList.length > 1 ? `${dragList.length} items` : doc.visible_name);
        e.dataTransfer.effectAllowed = "move";
      });

      element.addEventListener("dragend", () => {
        element.classList.remove("is-dragging");
        state.draggedDoc = null;
        state.draggedDocs = [];
        document.querySelectorAll(".drag-over").forEach((d) => d.classList.remove("drag-over"));
        document.querySelectorAll(".breadcrumb-drop-target").forEach((b) => b.classList.remove("breadcrumb-drop-target"));
        if (el.docGrid) el.docGrid.classList.remove("grid-drop-active");
      });

      if (isFolder) {
        element.addEventListener("dragover", (e) => {
          e.preventDefault();
          e.stopPropagation();
          const dragged = state.draggedDocs && state.draggedDocs.length > 0
            ? state.draggedDocs
            : (state.draggedDoc ? [state.draggedDoc] : []);
          if (dragged.length > 0 && dragged.every((d) => d.id === doc.id)) {
            e.dataTransfer.dropEffect = "none";
            return;
          }
          e.dataTransfer.dropEffect = dragged.length > 0 ? "move" : "copy";
          element.classList.add("drag-over");
        });

        element.addEventListener("dragleave", (e) => {
          if (!element.contains(e.relatedTarget)) {
            element.classList.remove("drag-over");
          }
        });

        element.addEventListener("drop", async (e) => {
          e.preventDefault();
          e.stopPropagation();
          element.classList.remove("drag-over");

          const dragged = state.draggedDocs && state.draggedDocs.length > 0
            ? state.draggedDocs
            : (state.draggedDoc ? [state.draggedDoc] : []);
          if (dragged.length > 0) {
            const validDragged = dragged.filter((d) => d.id !== doc.id);
            if (validDragged.length === 1) {
              await moveItemToFolder(validDragged[0].id, validDragged[0].visible_name || validDragged[0].name, doc.id, doc.visible_name);
            } else if (validDragged.length > 1) {
              await executeBulkMove(validDragged, doc.id, doc.visible_name);
            }
          } else if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
            await uploadExternalFiles(e.dataTransfer.files, doc.id, doc.visible_name);
          }
        });
      }
    }

    // Click on item body toggles selection in Selection Mode, otherwise opens folder / document
    element.addEventListener("click", (e) => {
      if (e.target.closest(".card-menu-wrapper") || e.target.closest(".doc-select-hit") || e.target.closest(".btn-restore-inline")) return;
      if (isTrashed) {
        if (window.innerWidth <= 768) openMobileActionTray(doc);
        return;
      }
      if (state.selectionMode) {
        e.preventDefault();
        toggleDocSelection(doc.id, { shiftKey: e.shiftKey });
        return;
      }
      if (isFolder) {
        state.folderPath.push({ id: doc.id, name: doc.visible_name });
        navigateToFolder(doc.id);
      } else {
        openReader(doc.id);
      }
    });

    // Ellipsis Menu Toggle
    const btnMenu = element.querySelector(".btn-card-menu");
    const menuDropdown = element.querySelector(".card-menu-dropdown");
    btnMenu.addEventListener("click", (e) => {
      e.stopPropagation();
      if (window.innerWidth <= 768) {
        openMobileActionTray(doc);
      } else {
        const isOpen = menuDropdown.style.display === "block";
        document.querySelectorAll(".card-menu-dropdown").forEach((d) => (d.style.display = "none"));
        document.querySelectorAll(".doc-card, .doc-list-item").forEach((c) => c.classList.remove("is-menu-open"));
        if (!isOpen) {
          menuDropdown.style.display = "block";
          element.classList.add("is-menu-open");
          positionDropdownInViewport(menuDropdown);
        }
      }
    });

    // Long-press affordance on touch devices
    let touchTimer = null;
    element.addEventListener("touchstart", (e) => {
      if (e.target.closest(".card-menu-wrapper")) return;
      touchTimer = setTimeout(() => {
        if (navigator.vibrate) navigator.vibrate(25);
        openMobileActionTray(doc);
      }, 500);
    }, { passive: true });
    element.addEventListener("touchend", () => clearTimeout(touchTimer));
    element.addEventListener("touchmove", () => clearTimeout(touchTimer));

    // Menu Actions
    const mOpen = element.querySelector(".menu-item-open");
    if (mOpen) {
      mOpen.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        if (isFolder) {
          state.folderPath.push({ id: doc.id, name: doc.visible_name });
          navigateToFolder(doc.id);
        } else {
          openReader(doc.id);
        }
      });
    }

    const mReadTab = element.querySelector(".menu-item-read-tab");
    if (mReadTab) {
      mReadTab.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
      });
    }

    const mExport = element.querySelector(".menu-item-export");
    if (mExport) {
      mExport.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
      });
    }

    const mOpt = element.querySelector(".menu-item-optimize");
    if (mOpt) {
      mOpt.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        openConverterModal(doc.id, doc.visible_name);
      });
    }

    const mEx = element.querySelector(".menu-item-exclude");
    if (mEx) {
      mEx.addEventListener("click", async (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        try {
          await fetch(`/api/documents/${doc.id}/indexing-toggle`, { method: "POST" });
          fetchDocuments();
        } catch (err) {
          console.error("Failed to toggle exclusion", err);
        }
      });
    }

    const mCopy = element.querySelector(".menu-item-copy-id");
    if (mCopy) {
      mCopy.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        navigator.clipboard.writeText(doc.id).then(() => {
          mCopy.innerHTML = `${ICONS.check}<span>Copied!</span>`;
          setTimeout(() => {
            mCopy.innerHTML = `${ICONS.copy}<span>Copy ID</span>`;
          }, 1500);
        });
      });
    }

    const mNewSubfolder = element.querySelector(".menu-item-new-subfolder");
    if (mNewSubfolder) {
      mNewSubfolder.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        openNewFolderModal({ id: doc.id, name: doc.visible_name });
      });
    }

    const mMove = element.querySelector(".menu-item-move");
    if (mMove) {
      mMove.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        openMoveFolderModal(doc);
      });
    }

    const mSelect = element.querySelector(".menu-item-select");
    if (mSelect) {
      mSelect.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        enterSelectionMode(doc.id);
      });
    }

    const mFav = element.querySelector(".menu-item-favourite");
    if (mFav) {
      mFav.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        toggleFavouriteDocument(doc);
      });
    }

    const mRename = element.querySelector(".menu-item-rename");
    if (mRename) {
      mRename.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        openRenameDocModal(doc);
      });
    }

    const mRestore = element.querySelector(".menu-item-restore");
    if (mRestore) {
      mRestore.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        restoreDocument(doc);
      });
    }

    const btnRestoreInline = element.querySelector(".btn-restore-inline");
    if (btnRestoreInline) {
      btnRestoreInline.addEventListener("click", (e) => {
        e.stopPropagation();
        restoreDocument(doc);
      });
    }

    const mDelete = element.querySelector(".menu-item-delete");
    if (mDelete) {
      mDelete.addEventListener("click", (e) => {
        e.stopPropagation();
        menuDropdown.style.display = "none";
        confirmDeleteDocument(doc);
      });
    }

    if (isFolder && state.viewMode !== "list") {
      if (!folderRow) {
        folderRow = document.createElement("div");
        folderRow.className = "folder-row";
        el.docGrid.prepend(folderRow);
      }
      folderRow.appendChild(element);
    } else {
      el.docGrid.appendChild(element);
    }
  });

  updateSelectionUI();
}

// Close card menus on outside click
document.addEventListener("click", (e) => {
  if (!e.target.closest(".card-menu-wrapper")) {
    document.querySelectorAll(".card-menu-dropdown").forEach((d) => (d.style.display = "none"));
    document.querySelectorAll(".doc-card, .doc-list-item").forEach((c) => c.classList.remove("is-menu-open"));
  }
});

// --- Mobile Action Tray Controller ---
let selectedMobileDoc = null;

function openMobileActionTray(doc) {
  if (!el.mobileActionTray) return;
  selectedMobileDoc = doc;

  const isFolder = doc.type === "CollectionType";
  const isExcluded = doc.exclude_from_search || doc.effective_exclude;
  const isTrashed = state.currentFilter === "trash" || doc.parent_id === "trash" || Boolean(doc.deleted);
  const isPinned = Boolean(doc.pinned);
  const pageCount = doc.page_count || 0;

  if (isFolder) {
    el.trayDocIcon.innerHTML = ICONS.folder;
  } else if (doc.file_type === "pdf") {
    el.trayDocIcon.innerHTML = ICONS.pdf;
  } else if (doc.file_type === "epub") {
    el.trayDocIcon.innerHTML = ICONS.epub;
  } else {
    el.trayDocIcon.innerHTML = ICONS.notebook;
  }

  el.trayDocTitle.textContent = doc.visible_name;
  const statusStr = isTrashed ? "In Trash" : (isExcluded ? "Excluded from Search" : "Indexed");
  el.trayDocMeta.textContent = isFolder
    ? `Folder • ${statusStr}`
    : `${doc.file_type === "notebook" ? "Notebook" : (doc.file_type || "Document").toUpperCase()} • ${pageCount} ${pageCount === 1 ? "page" : "pages"} • ${statusStr}`;

  if (el.trayBtnOpen) el.trayBtnOpen.style.display = isTrashed ? "none" : "flex";
  el.trayLabelOpen.textContent = isFolder ? "Open Folder" : "Open & Read";

  if (el.trayBtnReadTab) {
    if (isFolder || isTrashed) {
      el.trayBtnReadTab.style.display = "none";
    } else {
      el.trayBtnReadTab.style.display = "flex";
      el.trayBtnReadTab.href = `/?read=${doc.id}`;
      el.trayBtnReadTab.onclick = () => closeMobileActionTray();
    }
  }

  if (el.trayBtnType) {
    el.trayBtnType.style.display = !isTrashed && !isFolder && (doc.file_type === "notebook" || !doc.file_type) ? "flex" : "none";
  }

  if (el.trayBtnOptimize) {
    el.trayBtnOptimize.style.display = !isTrashed && !isFolder ? "flex" : "none";
  }

  if (el.trayBtnNewSubfolder) {
    el.trayBtnNewSubfolder.style.display = !isTrashed && isFolder ? "flex" : "none";
  }

  if (el.trayBtnMove) el.trayBtnMove.style.display = isTrashed ? "none" : "flex";
  if (el.trayBtnSelect) el.trayBtnSelect.style.display = isTrashed ? "none" : "flex";
  if (el.trayBtnDelete) el.trayBtnDelete.style.display = isTrashed ? "none" : "flex";
  if (el.trayBtnRestore) el.trayBtnRestore.style.display = isTrashed ? "flex" : "none";

  if (el.trayBtnFavourite) {
    el.trayBtnFavourite.style.display = isTrashed ? "none" : "flex";
    if (el.trayIconFavourite) el.trayIconFavourite.innerHTML = isPinned ? ICONS.starFilled : ICONS.star;
    if (el.trayLabelFavourite) el.trayLabelFavourite.textContent = isPinned ? "Remove from Favourites" : "Add to Favourites";
    if (el.trayDescFavourite) el.trayDescFavourite.textContent = isPinned ? "Unpin from Favourites in your library and on tablet" : "Pin to Favourites in your library and on tablet";
  }

  if (el.trayBtnRename) {
    el.trayBtnRename.style.display = isTrashed ? "none" : "flex";
  }

  if (el.trayBtnExport) {
    el.trayBtnExport.style.display = isTrashed ? "none" : "flex";
    const exportLabel = el.trayBtnExport.querySelector(".tray-btn-text strong");
    const exportDesc = el.trayBtnExport.querySelector(".tray-btn-text span");
    if (exportLabel && exportDesc) {
      if (isFolder) {
        exportLabel.textContent = "Download Folder (ZIP)";
        exportDesc.textContent = "Download complete folder contents recursively";
      } else {
        exportLabel.textContent = "Download Annotated PDF";
        exportDesc.textContent = "Download vector PDF with handwriting";
      }
    }
  }

  if (el.trayBtnExclude) {
    el.trayBtnExclude.style.display = isTrashed ? "none" : "flex";
    if (isExcluded) {
      el.trayIconExclude.innerHTML = ICONS.check;
      el.trayLabelExclude.textContent = "Include in Search & Tasks";
      el.trayDescExclude.textContent = "Include in search and task aggregation";
    } else {
      el.trayIconExclude.innerHTML = ICONS.exclude;
      el.trayLabelExclude.textContent = "Exclude from Search & Tasks";
      el.trayDescExclude.textContent = "Hide from search and exclude tasks from task list";
    }
  }

  el.mobileActionTray.style.display = "flex";
  requestAnimationFrame(() => {
    el.mobileActionTray.classList.add("active");
  });
}

function closeMobileActionTray() {
  if (!el.mobileActionTray) return;
  el.mobileActionTray.classList.remove("active");
  setTimeout(() => {
    if (!el.mobileActionTray.classList.contains("active")) {
      el.mobileActionTray.style.display = "none";
    }
  }, 240);
}

if (el.trayBtnCancel) {
  el.trayBtnCancel.addEventListener("click", closeMobileActionTray);
}

if (el.mobileActionTray) {
  el.mobileActionTray.addEventListener("click", (e) => {
    if (e.target === el.mobileActionTray) {
      closeMobileActionTray();
    }
  });
}

if (el.trayBtnOpen) {
  el.trayBtnOpen.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    if (doc.type === "CollectionType") {
      state.folderPath.push({ id: doc.id, name: doc.visible_name });
      navigateToFolder(doc.id);
    } else {
      openReader(doc.id);
    }
  });
}

if (el.trayBtnType) {
  el.trayBtnType.addEventListener("click", async () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    await openReader(doc.id);
    if (el.btnReaderTypeToggle) {
      el.btnReaderTypeToggle.click();
    }
  });
}

if (el.trayBtnOptimize) {
  el.trayBtnOptimize.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    openConverterModal(doc.id, doc.visible_name);
  });
}

if (el.trayBtnExport) {
  el.trayBtnExport.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    if (doc.type === "CollectionType") {
      window.open(`/api/documents/${doc.id}/export/zip`, "_blank");
    } else {
      window.open(`/api/documents/${doc.id}/export/pdf?dark=${state.appTheme === "dark"}`, "_blank");
    }
  });
}

if (el.trayBtnExclude) {
  el.trayBtnExclude.addEventListener("click", async () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    try {
      await fetch(`/api/documents/${doc.id}/indexing-toggle`, { method: "POST" });
      fetchDocuments();
    } catch (err) {
      console.error("Failed to toggle exclusion", err);
    }
  });
}

if (el.trayBtnNewSubfolder) {
  el.trayBtnNewSubfolder.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    openNewFolderModal({ id: doc.id, name: doc.visible_name });
  });
}

if (el.trayBtnMove) {
  el.trayBtnMove.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    openMoveFolderModal(doc);
  });
}

if (el.trayBtnSelect) {
  el.trayBtnSelect.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    enterSelectionMode(doc.id);
  });
}

if (el.trayBtnFavourite) {
  el.trayBtnFavourite.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    toggleFavouriteDocument(doc);
  });
}

if (el.trayBtnRename) {
  el.trayBtnRename.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    openRenameDocModal(doc);
  });
}

if (el.trayBtnRestore) {
  el.trayBtnRestore.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    restoreDocument(doc);
  });
}

if (el.trayBtnDelete) {
  el.trayBtnDelete.addEventListener("click", () => {
    if (!selectedMobileDoc) return;
    const doc = selectedMobileDoc;
    closeMobileActionTray();
    confirmDeleteDocument(doc);
  });
}

// --- Selection Mode & Bulk Move Controller ---
const RECENT_MOVE_FOLDERS_KEY = "rmc_recent_move_folders";

function announceBulkStatus(message) {
  if (!el.bulkStatusLive) return;
  el.bulkStatusLive.textContent = "";
  requestAnimationFrame(() => {
    if (el.bulkStatusLive) el.bulkStatusLive.textContent = message;
  });
}

function getSelectedDocs() {
  const byId = new Map((state.currentRenderedDocs || []).map((d) => [d.id, d]));
  const result = [];
  for (const id of state.selectedDocIds) {
    const doc = byId.get(id);
    if (doc) result.push(doc);
  }
  return result;
}

function enterSelectionMode(initialDocId = null) {
  state.selectionMode = true;
  if (initialDocId) {
    state.selectedDocIds.add(initialDocId);
    state.lastSelectedDocId = initialDocId;
  }
  syncSelectionClasses();
  updateSelectionUI();
  announceBulkStatus(initialDocId ? "Selection mode active, 1 item selected" : "Selection mode active");
}

function exitSelectionMode(announce = false) {
  const wasActive = state.selectionMode || state.selectedDocIds.size > 0;
  state.selectionMode = false;
  state.selectedDocIds.clear();
  state.lastSelectedDocId = null;
  syncSelectionClasses();
  updateSelectionUI();
  if (announce && wasActive) announceBulkStatus("Selection cleared");
}

function toggleDocSelection(docId, { shiftKey = false, forceChecked = null } = {}) {
  const docs = state.currentRenderedDocs || [];
  if (shiftKey && state.lastSelectedDocId && state.lastSelectedDocId !== docId) {
    const startIdx = docs.findIndex((d) => d.id === state.lastSelectedDocId);
    const endIdx = docs.findIndex((d) => d.id === docId);
    if (startIdx !== -1 && endIdx !== -1) {
      const [lo, hi] = startIdx < endIdx ? [startIdx, endIdx] : [endIdx, startIdx];
      const shouldSelect = forceChecked !== null ? forceChecked : !state.selectedDocIds.has(docId);
      for (let i = lo; i <= hi; i += 1) {
        if (shouldSelect) state.selectedDocIds.add(docs[i].id);
        else state.selectedDocIds.delete(docs[i].id);
      }
      state.lastSelectedDocId = docId;
      if (state.selectedDocIds.size > 0) state.selectionMode = true;
      syncSelectionClasses();
      updateSelectionUI();
      return;
    }
  }

  const nextChecked = forceChecked !== null ? forceChecked : !state.selectedDocIds.has(docId);
  if (nextChecked) {
    state.selectedDocIds.add(docId);
    state.selectionMode = true;
  } else {
    state.selectedDocIds.delete(docId);
  }
  state.lastSelectedDocId = docId;
  syncSelectionClasses();
  updateSelectionUI();
}

function syncSelectionClasses() {
  if (!el.docGrid) return;
  el.docGrid.querySelectorAll("[data-doc-id]").forEach((card) => {
    const id = card.dataset.docId;
    const selected = state.selectedDocIds.has(id);
    card.classList.toggle("is-selected", selected);
    const cb = card.querySelector(".doc-select-checkbox");
    if (cb && cb.checked !== selected) cb.checked = selected;
  });
}

function updateSelectionUI() {
  const docs = state.currentRenderedDocs || [];
  const count = state.selectedDocIds.size;
  const active = (state.selectionMode || count > 0) && state.currentView === "library";

  if (el.libraryView) {
    el.libraryView.classList.toggle("is-selecting", active);
  }
  document.documentElement.classList.toggle("has-bulk-bar", active);

  if (el.btnSelectMode) {
    el.btnSelectMode.setAttribute("aria-pressed", active ? "true" : "false");
  }

  if (el.bulkActionBar) {
    el.bulkActionBar.hidden = !active;
  }

  if (el.bulkSelectedCount) {
    el.bulkSelectedCount.textContent = `${count} selected`;
  }

  if (el.bulkSelectAll) {
    const total = docs.length;
    el.bulkSelectAll.checked = total > 0 && count === total;
    el.bulkSelectAll.indeterminate = count > 0 && count < total;
    el.bulkSelectAll.disabled = total === 0;
  }

  if (el.btnBulkMove) {
    el.btnBulkMove.setAttribute("aria-disabled", count === 0 ? "true" : "false");
  }

  if (el.btnBulkMoveUp) {
    const hasParent = state.folderPath.length > 1;
    el.btnBulkMoveUp.hidden = !hasParent;
    if (hasParent) {
      const parentTarget = state.folderPath[state.folderPath.length - 2];
      el.btnBulkMoveUp.textContent = parentTarget.id === "" ? "Move to Home" : `Move to "${parentTarget.name}"`;
      el.btnBulkMoveUp.setAttribute("aria-disabled", count === 0 ? "true" : "false");
    }
  }

  if (el.btnBulkSelectNotebooks) {
    const selectableNotebooks = docs.filter(
      (d) => d.type !== "CollectionType" && !(state.currentFolder === "" && (d.visible_name || "").trim().toLowerCase() === "tasks")
    );
    el.btnBulkSelectNotebooks.hidden = selectableNotebooks.length === 0;
  }
}

if (el.btnSelectMode) {
  el.btnSelectMode.addEventListener("click", () => {
    if (state.selectionMode || state.selectedDocIds.size > 0) {
      exitSelectionMode(true);
    } else {
      enterSelectionMode();
    }
  });
}

if (el.bulkSelectAll) {
  el.bulkSelectAll.addEventListener("change", () => {
    const docs = state.currentRenderedDocs || [];
    if (el.bulkSelectAll.checked) {
      docs.forEach((d) => state.selectedDocIds.add(d.id));
    } else {
      state.selectedDocIds.clear();
    }
    syncSelectionClasses();
    updateSelectionUI();
    announceBulkStatus(`${state.selectedDocIds.size} selected`);
  });
}

if (el.btnBulkSelectNotebooks) {
  el.btnBulkSelectNotebooks.addEventListener("click", () => {
    const docs = state.currentRenderedDocs || [];
    const notebooks = docs.filter(
      (d) => d.type !== "CollectionType" && !(state.currentFolder === "" && (d.visible_name || "").trim().toLowerCase() === "tasks")
    );
    state.selectedDocIds.clear();
    notebooks.forEach((d) => state.selectedDocIds.add(d.id));
    state.selectionMode = true;
    syncSelectionClasses();
    updateSelectionUI();
    announceBulkStatus(`Selected ${notebooks.length} ${notebooks.length === 1 ? "notebook" : "notebooks"}`);
  });
}

if (el.btnBulkMove) {
  el.btnBulkMove.addEventListener("click", () => {
    if (el.btnBulkMove.getAttribute("aria-disabled") === "true") return;
    const selected = getSelectedDocs();
    if (selected.length === 0) return;
    openMoveFolderModal(selected);
  });
}

if (el.btnBulkMoveUp) {
  el.btnBulkMoveUp.addEventListener("click", async () => {
    if (el.btnBulkMoveUp.getAttribute("aria-disabled") === "true") return;
    if (state.folderPath.length < 2) return;
    const selected = getSelectedDocs();
    if (selected.length === 0) return;
    const parentTarget = state.folderPath[state.folderPath.length - 2];
    await executeBulkMove(selected, parentTarget.id, parentTarget.name);
  });
}

if (el.btnBulkCancel) {
  el.btnBulkCancel.addEventListener("click", () => exitSelectionMode(true));
}

// Roving tabindex fallback for role="toolbar" when native focusgroup is unsupported
if (el.bulkActionBar && !("focusGroup" in HTMLElement.prototype)) {
  const getToolbarItems = () =>
    Array.from(el.bulkActionBar.querySelectorAll("button:not([hidden]), input[type='checkbox']:not(:disabled)"))
      .filter((node) => !node.closest("[hidden]"));

  const syncToolbarTabStops = (activeNode = null) => {
    const items = getToolbarItems();
    const target = activeNode && items.includes(activeNode) ? activeNode : items[0];
    items.forEach((item) => {
      item.tabIndex = item === target ? 0 : -1;
    });
  };

  syncToolbarTabStops();
  el.bulkActionBar.addEventListener("focusin", ({ target }) => {
    const items = getToolbarItems();
    if (items.includes(target)) syncToolbarTabStops(target);
  });
  el.bulkActionBar.addEventListener("keydown", (e) => {
    const items = getToolbarItems();
    if (!items.length) return;
    const idx = items.indexOf(document.activeElement);
    if (idx === -1) return;
    const rtl = getComputedStyle(el.bulkActionBar).direction === "rtl";
    let nextIdx = null;
    if (e.key === "ArrowRight") nextIdx = (idx + (rtl ? -1 : 1) + items.length) % items.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx + (rtl ? 1 : -1) + items.length) % items.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = items.length - 1;
    if (nextIdx !== null) {
      e.preventDefault();
      syncToolbarTabStops(items[nextIdx]);
      items[nextIdx].focus();
    }
  });
}

// --- Folder Management & Move / Bulk Move Dialog Controller ---
let docsBeingMoved = [];
let selectedTargetFolderId = null;
let allLibraryFolders = [];
let visibleMoveTargets = [];

function getRecentMoveFolders() {
  try {
    const raw = JSON.parse(localStorage.getItem(RECENT_MOVE_FOLDERS_KEY) || "[]");
    return Array.isArray(raw) ? raw.slice(0, 4) : [];
  } catch {
    return [];
  }
}

function recordRecentMoveFolder(id, name) {
  try {
    const next = [{ id: id || "", name: name || "Home" }, ...getRecentMoveFolders().filter((f) => (f.id || "") !== (id || ""))].slice(0, 4);
    localStorage.setItem(RECENT_MOVE_FOLDERS_KEY, JSON.stringify(next));
  } catch (_) {}
}

function isProtectedTasksNotebook(doc) {
  return doc && doc.type !== "CollectionType" && (doc.visible_name || "").trim().toLowerCase() === "tasks";
}

function computeInvalidMoveTargetIds(items) {
  const invalidFolderIds = new Set();
  const folderIds = items.filter((d) => d.type === "CollectionType").map((d) => d.id);
  folderIds.forEach((fid) => invalidFolderIds.add(fid));
  if (invalidFolderIds.size > 0) {
    let added = true;
    while (added) {
      added = false;
      allLibraryFolders.forEach((f) => {
        if (!invalidFolderIds.has(f.id) && invalidFolderIds.has(f.parent_id)) {
          invalidFolderIds.add(f.id);
          added = true;
        }
      });
    }
  }
  return invalidFolderIds;
}

function updateQuickFolderPlaceholder() {
  if (!el.inputQuickNewFolder) return;
  if (selectedTargetFolderId) {
    const target = allLibraryFolders.find((f) => f.id === selectedTargetFolderId);
    el.inputQuickNewFolder.placeholder = target
      ? `New subfolder inside "${target.visible_name}"...`
      : "New subfolder here...";
  } else {
    el.inputQuickNewFolder.placeholder = "New folder in Home...";
  }
}

function selectMoveTarget(folderId, folderName) {
  selectedTargetFolderId = folderId;
  if (el.btnMoveFolderSubmit) {
    el.btnMoveFolderSubmit.disabled = false;
    const n = docsBeingMoved.length;
    const destLabel = folderId === "" ? "Home" : `"${folderName}"`;
    el.btnMoveFolderSubmit.textContent = n > 1 ? `Move ${n} Items to ${destLabel}` : `Move to ${destLabel}`;
  }
  if (el.folderTreeContainer) {
    el.folderTreeContainer.querySelectorAll(".folder-tree-item").forEach((r) => {
      const match = r.dataset.folderId === (folderId || "");
      r.classList.toggle("selected", match);
      r.setAttribute("aria-selected", match ? "true" : "false");
    });
  }
  if (el.moveRecentChips) {
    el.moveRecentChips.querySelectorAll(".move-recent-chip").forEach((c) => {
      c.classList.toggle("selected", c.dataset.folderId === (folderId || ""));
    });
  }
  updateQuickFolderPlaceholder();
}

function renderRecentMoveFolders(invalidFolderIds) {
  if (!el.moveRecentSection || !el.moveRecentChips) return;
  const folderById = new Map(allLibraryFolders.map((f) => [f.id, f]));
  const recents = getRecentMoveFolders()
    .map((entry) => {
      if (!entry.id) return { id: "", name: "Home" };
      const live = folderById.get(entry.id);
      return live ? { id: live.id, name: live.visible_name } : null;
    })
    .filter((entry) => entry && !invalidFolderIds.has(entry.id));

  if (recents.length === 0) {
    el.moveRecentSection.hidden = true;
    el.moveRecentChips.innerHTML = "";
    return;
  }

  el.moveRecentSection.hidden = false;
  el.moveRecentChips.innerHTML = "";
  recents.forEach((entry) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = `move-recent-chip${selectedTargetFolderId === entry.id ? " selected" : ""}`;
    chip.dataset.folderId = entry.id;
    chip.textContent = entry.name;
    chip.addEventListener("click", () => selectMoveTarget(entry.id, entry.name));
    chip.addEventListener("dblclick", () => {
      selectMoveTarget(entry.id, entry.name);
      submitMoveFolderModal();
    });
    el.moveRecentChips.appendChild(chip);
  });
}

async function openMoveFolderModal(docOrDocs) {
  if (!el.moveFolderModal) return;
  const items = Array.isArray(docOrDocs) ? docOrDocs.filter(Boolean) : (docOrDocs ? [docOrDocs] : []);
  if (items.length === 0) return;

  docsBeingMoved = items;
  selectedTargetFolderId = null;
  if (el.btnMoveFolderSubmit) {
    el.btnMoveFolderSubmit.disabled = true;
    el.btnMoveFolderSubmit.textContent = items.length > 1 ? `Move ${items.length} Items` : "Move Here";
  }
  if (el.moveModalTitle) {
    el.moveModalTitle.textContent = items.length > 1 ? `Move ${items.length} Items` : "Move to Folder";
  }
  if (el.moveModalDocTitle) {
    el.moveModalDocTitle.textContent = items.length === 1
      ? items[0].visible_name
      : `${items.length} selected items`;
  }
  if (el.moveModalItemsPreview) {
    if (items.length > 1) {
      const preview = items.slice(0, 3);
      const extra = items.length - preview.length;
      el.moveModalItemsPreview.innerHTML =
        preview.map((d) => `<span class="move-item-chip" title="${escapeHtml(d.visible_name)}"><span>${escapeHtml(d.visible_name)}</span></span>`).join("") +
        (extra > 0 ? `<span class="move-item-chip"><span>+${extra} more</span></span>` : "");
      el.moveModalItemsPreview.hidden = false;
    } else {
      el.moveModalItemsPreview.hidden = true;
      el.moveModalItemsPreview.innerHTML = "";
    }
  }
  if (el.moveModalWarning) {
    const hasTasksNotebook = items.some(isProtectedTasksNotebook);
    if (hasTasksNotebook) {
      el.moveModalWarning.textContent = items.length === 1
        ? "The Tasks notebook stays on Home and cannot be moved into a folder."
        : "The Tasks notebook stays on Home and will be skipped when moving into a folder.";
      el.moveModalWarning.hidden = false;
    } else {
      el.moveModalWarning.hidden = true;
      el.moveModalWarning.textContent = "";
    }
  }

  if (el.inputQuickNewFolder) el.inputQuickNewFolder.value = "";
  if (el.inputFolderSearch) el.inputFolderSearch.value = "";
  updateQuickFolderPlaceholder();

  if (typeof el.moveFolderModal.showModal === "function") {
    if (!el.moveFolderModal.open) el.moveFolderModal.showModal();
  } else {
    el.moveFolderModal.setAttribute("open", "");
  }

  try {
    const res = await fetch("/api/folders");
    if (!res.ok) return;
    allLibraryFolders = await res.json();
    renderFolderTree();
    if (el.inputFolderSearch) el.inputFolderSearch.focus();
  } catch (err) {
    console.error("Failed to load folders", err);
  }
}

function closeMoveFolderModal() {
  if (el.moveFolderModal) {
    if (typeof el.moveFolderModal.close === "function" && el.moveFolderModal.open) {
      el.moveFolderModal.close();
    } else {
      el.moveFolderModal.removeAttribute("open");
    }
  }
  docsBeingMoved = [];
  selectedTargetFolderId = null;
}

function renderFolderTree() {
  if (!el.folderTreeContainer) return;
  el.folderTreeContainer.innerHTML = "";

  const q = (el.inputFolderSearch ? el.inputFolderSearch.value : "").trim().toLowerCase();

  const rootItem = {
    id: "",
    visible_name: "Home (Root Library)",
    path: "Home",
    depth: 0,
    parent_id: null,
  };

  const invalidFolderIds = computeInvalidMoveTargetIds(docsBeingMoved);
  const onlyTasksNotebook = docsBeingMoved.length === 1 && isProtectedTasksNotebook(docsBeingMoved[0]);
  const parentSet = new Set(docsBeingMoved.map((d) => d.parent_id || ""));
  const commonParentId = parentSet.size === 1 ? Array.from(parentSet)[0] : null;

  renderRecentMoveFolders(invalidFolderIds);

  const itemsToRender = [rootItem, ...allLibraryFolders].filter((item) => {
    if (!q) return true;
    return item.visible_name.toLowerCase().includes(q) || item.path.toLowerCase().includes(q);
  });

  visibleMoveTargets = [];

  if (itemsToRender.length === 0) {
    const empty = document.createElement("div");
    empty.className = "modal-hint";
    empty.style.padding = "1rem";
    empty.style.textAlign = "center";
    empty.textContent = "No matching folders. Create one below.";
    el.folderTreeContainer.appendChild(empty);
    return;
  }

  itemsToRender.forEach((item) => {
    const isCurrent = commonParentId !== null && commonParentId === item.id;
    const isInvalidFolder = invalidFolderIds.has(item.id);
    const isBlockedTasksDest = onlyTasksNotebook && item.id !== "";
    const isDisabled = isInvalidFolder || isBlockedTasksDest;
    const isSelected = selectedTargetFolderId === item.id;

    const row = document.createElement("button");
    row.type = "button";
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", isSelected ? "true" : "false");
    row.dataset.folderId = item.id;
    row.className = `folder-tree-item${isSelected ? " selected" : ""}${isDisabled ? " disabled" : ""}`;
    row.disabled = isDisabled;

    const indentPx = Math.min((item.depth || 0) * 18, 120);
    row.style.paddingLeft = `${indentPx + 12}px`;

    const icon = item.id === ""
      ? `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"></path><polyline points="9 22 9 12 15 12 15 22"></polyline></svg>`
      : ICONS.folder;
    let badge = "";
    if (isCurrent) {
      badge = `<span class="folder-tree-badge">Current</span>`;
    } else if (isInvalidFolder) {
      badge = `<span class="folder-tree-badge">Selected folder</span>`;
    } else if (isBlockedTasksDest) {
      badge = `<span class="folder-tree-badge">Root only</span>`;
    }

    row.innerHTML = `
      <span>${icon}</span>
      <span class="folder-tree-name" title="${escapeHtml(item.path)}">${escapeHtml(item.visible_name)}</span>
      ${badge}
    `;

    if (!isDisabled) {
      visibleMoveTargets.push({ id: item.id, name: item.id === "" ? "Home" : item.visible_name, row });
      row.addEventListener("click", () => {
        selectMoveTarget(item.id, item.id === "" ? "Home" : item.visible_name);
      });
      row.addEventListener("dblclick", () => {
        selectMoveTarget(item.id, item.id === "" ? "Home" : item.visible_name);
        submitMoveFolderModal();
      });
    }

    el.folderTreeContainer.appendChild(row);
  });
}

async function undoMoveBatch(movedItems) {
  if (!Array.isArray(movedItems) || movedItems.length === 0) return;
  try {
    const res = await fetch("/api/documents/bulk-move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        moves: movedItems.map((m) => ({ doc_id: m.id, parent_id: m.previous_parent_id || "" })),
      }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Failed to undo move", "error");
      return;
    }
    const data = await res.json();
    const restoredCount = data.result ? data.result.moved_count : movedItems.length;
    showToast(`Restored ${restoredCount} ${restoredCount === 1 ? "item" : "items"}`, "success");
    announceBulkStatus(`Restored ${restoredCount} items`);
    await fetchDocuments();
  } catch (err) {
    console.error("Failed to undo move", err);
    showToast("Error undoing move", "error");
  }
}

async function executeBulkMove(items, targetFolderId, targetFolderName, { exitSelect = true } = {}) {
  if (!Array.isArray(items) || items.length === 0) return false;
  const destName = targetFolderId ? (targetFolderName || "folder") : "Home";

  try {
    const res = await fetch("/api/documents/bulk-move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        doc_ids: items.map((d) => d.id),
        parent_id: targetFolderId || "",
      }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Failed to move items", "error");
      return false;
    }
    const data = await res.json();
    const result = data.result || {};
    const moved = result.moved || [];
    const errors = result.errors || [];
    const skipped = result.skipped || [];

    if (moved.length > 0) {
      recordRecentMoveFolder(targetFolderId || "", destName);
      if (state.currentDoc && moved.some((m) => m.id === state.currentDoc.id)) {
        state.currentDoc.parent_id = targetFolderId || "";
      }
      // If the currently open folder itself was moved, return cleanly to Home
      if (state.currentFolder && moved.some((m) => m.id === state.currentFolder)) {
        state.folderPath = [{ id: "", name: "Home" }];
        state.currentFolder = "";
        renderBreadcrumbs();
        updateFolderExclusionButton();
      }
    }

    if (exitSelect && state.selectionMode) {
      exitSelectionMode(false);
    }

    if (moved.length > 0) {
      const label = moved.length === 1
        ? `Moved "${moved[0].visible_name}" to ${destName}`
        : `Moved ${moved.length} items to ${destName}`;
      const suffix = errors.length > 0 ? ` (${errors.length} skipped)` : "";
      showToast(`${label}${suffix}`, errors.length > 0 ? "warning" : "success", 7000, {
        actionLabel: "Undo",
        onAction: () => undoMoveBatch(moved),
      });
      announceBulkStatus(`${label}${suffix}`);
    } else if (errors.length > 0) {
      showToast(errors[0].error || "Could not move selected items", "error");
    } else if (skipped.length > 0) {
      showToast(
        skipped.length === 1 ? `Already in ${destName}` : `All ${skipped.length} items are already in ${destName}`,
        "info"
      );
    }

    await fetchDocuments();
    return moved.length > 0;
  } catch (err) {
    console.error("Failed to bulk move items", err);
    showToast("Error moving items", "error");
    return false;
  }
}

async function submitMoveFolderModal() {
  if (!docsBeingMoved.length || selectedTargetFolderId === null) return;
  const itemsToMove = [...docsBeingMoved];
  const targetId = selectedTargetFolderId;
  const targetObj = allLibraryFolders.find((f) => f.id === targetId);
  const targetName = targetId === "" ? "Home" : (targetObj ? targetObj.visible_name : "folder");

  if (el.btnMoveFolderSubmit) {
    el.btnMoveFolderSubmit.disabled = true;
    el.btnMoveFolderSubmit.textContent = "Moving...";
  }
  try {
    closeMoveFolderModal();
    await executeBulkMove(itemsToMove, targetId, targetName, { exitSelect: true });
  } finally {
    if (el.btnMoveFolderSubmit) el.btnMoveFolderSubmit.disabled = false;
  }
}

if (el.btnMoveFolderClose) {
  el.btnMoveFolderClose.addEventListener("click", closeMoveFolderModal);
}

if (el.btnMoveFolderCancel) {
  el.btnMoveFolderCancel.addEventListener("click", closeMoveFolderModal);
}

if (el.moveFolderModal) {
  el.moveFolderModal.addEventListener("close", () => {
    el.moveFolderModal.returnValue = "";
    docsBeingMoved = [];
    selectedTargetFolderId = null;
  });

  // Fallback light-dismiss for browsers without <dialog closedby="any">
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutsideDialog = (e) => {
      const r = el.moveFolderModal.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    el.moveFolderModal.addEventListener("pointerdown", (e) => {
      pressedOutside = isOutsideDialog(e);
    });
    el.moveFolderModal.addEventListener("pointerup", (e) => {
      if (pressedOutside && isOutsideDialog(e)) closeMoveFolderModal();
    });
  }
}

if (el.inputFolderSearch) {
  el.inputFolderSearch.addEventListener("input", renderFolderTree);
  el.inputFolderSearch.addEventListener("keydown", (e) => {
    if (!visibleMoveTargets.length) return;
    const currentIdx = visibleMoveTargets.findIndex((t) => t.id === selectedTargetFolderId);
    if (e.key === "ArrowDown") {
      e.preventDefault();
      const next = visibleMoveTargets[(currentIdx + 1) % visibleMoveTargets.length];
      selectMoveTarget(next.id, next.name);
      next.row.scrollIntoView({ block: "nearest" });
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      const prev = visibleMoveTargets[(currentIdx - 1 + visibleMoveTargets.length) % visibleMoveTargets.length];
      selectMoveTarget(prev.id, prev.name);
      prev.row.scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (selectedTargetFolderId === null && visibleMoveTargets.length > 0) {
        selectMoveTarget(visibleMoveTargets[0].id, visibleMoveTargets[0].name);
      }
      if (selectedTargetFolderId !== null) {
        submitMoveFolderModal();
      }
    }
  });
}

if (el.btnMoveFolderSubmit) {
  el.btnMoveFolderSubmit.addEventListener("click", submitMoveFolderModal);
}

// --- Desktop Drag & Drop Handlers ---
async function moveItemToFolder(docId, docTitle, targetFolderId, targetFolderName) {
  if (!docId || docId === targetFolderId) return;
  await executeBulkMove(
    [{ id: docId, visible_name: docTitle }],
    targetFolderId,
    targetFolderName,
    { exitSelect: false }
  );
}

async function uploadExternalFiles(fileList, targetFolderId, targetFolderName) {
  if (!fileList || fileList.length === 0) return;
  const files = Array.from(fileList);

  const allowedExts = [".pdf", ".epub", ".cbz", ".jpg", ".jpeg", ".png", ".webp", ".doc", ".docx", ".odt", ".rtf", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods", ".md", ".markdown", ".txt"];
  const validFiles = files.filter((f) => {
    const lower = f.name.toLowerCase();
    return allowedExts.some((ext) => lower.endsWith(ext));
  });

  if (validFiles.length === 0) {
    showToast("Unsupported file type. Drop PDF, EPUB, CBZ, Word, PowerPoint, Excel, JPG, PNG, WebP, Markdown or TXT files.", "error");
    return;
  }

  showToast(`Importing ${validFiles.length} file(s) into "${targetFolderName}"...`, "info");

  const formData = new FormData();
  validFiles.forEach((f) => formData.append("files", f));
  formData.append("parent_id", targetFolderId || "");
  formData.append("device", "none");
  formData.append("quality_stop", "3");

  try {
    const res = await fetch("/api/documents/bulk-import", {
      method: "POST",
      body: formData,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Bulk import failed", "error");
      return;
    }
    const data = await res.json();
    const importedCount = data.imported ? data.imported.length : 0;
    const errorCount = data.errors ? data.errors.length : 0;

    if (errorCount > 0) {
      showToast(`Imported ${importedCount} file(s) with ${errorCount} warning(s)`, "warning");
    } else {
      showToast(`Successfully imported ${importedCount} file(s) into "${targetFolderName}"`, "success");
    }
    await fetchDocuments();
  } catch (err) {
    console.error("Failed to import dropped files", err);
    showToast("Failed to import dropped files", "error");
  }
}

// Attach drop listener to the library grid for external files
if (el.docGrid) {
  el.docGrid.addEventListener("dragover", (e) => {
    const isDesktop = !window.matchMedia("(pointer: coarse)").matches && window.innerWidth > 768;
    if (!isDesktop) return;
    if (!state.draggedDoc && e.dataTransfer.types && (e.dataTransfer.types.includes("Files") || e.dataTransfer.types.includes("application/x-moz-file"))) {
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      el.docGrid.classList.add("grid-drop-active");
    }
  });

  el.docGrid.addEventListener("dragleave", (e) => {
    if (!el.docGrid.contains(e.relatedTarget)) {
      el.docGrid.classList.remove("grid-drop-active");
    }
  });

  el.docGrid.addEventListener("drop", async (e) => {
    const isDesktop = !window.matchMedia("(pointer: coarse)").matches && window.innerWidth > 768;
    if (!isDesktop) return;
    el.docGrid.classList.remove("grid-drop-active");
    if (!state.draggedDoc && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      e.preventDefault();
      e.stopPropagation();
      const currentFolderName = state.folderPath.length > 0 ? state.folderPath[state.folderPath.length - 1].name : "Home";
      await uploadExternalFiles(e.dataTransfer.files, state.currentFolder || "", currentFolderName);
    }
  });
}

if (el.formQuickNewFolder) {
  el.formQuickNewFolder.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = (el.inputQuickNewFolder.value || "").trim();
    if (!name) {
      el.inputQuickNewFolder?.focus();
      return;
    }
    if (el.btnQuickCreateFolder) el.btnQuickCreateFolder.disabled = true;
    try {
      const parentId = selectedTargetFolderId !== null ? selectedTargetFolderId : (state.currentFolder || "");
      const res = await fetch("/api/folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, parent_id: parentId }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showToast(err.detail || "Failed to create folder", "error");
        return;
      }
      const data = await res.json();
      el.inputQuickNewFolder.value = "";
      const treeRes = await fetch("/api/folders");
      if (treeRes.ok) allLibraryFolders = await treeRes.json();
      selectedTargetFolderId = data.folder.id;
      renderFolderTree();
      selectMoveTarget(data.folder.id, data.folder.visible_name);
      showToast(`Created folder "${data.folder.visible_name}"`, "success");
    } catch (err) {
      console.error("Failed to create folder", err);
      showToast("Error creating folder", "error");
    } finally {
      if (el.btnQuickCreateFolder) el.btnQuickCreateFolder.disabled = false;
    }
  });
}

// Standalone New Folder / Subfolder Native Dialog
function updateNewFolderLocationHint() {
  if (!el.newFolderLocationHint || !el.selectNewFolderParent) return;
  const opt = el.selectNewFolderParent.options[el.selectNewFolderParent.selectedIndex];
  const label = opt ? opt.dataset.path || opt.textContent.trim() : "Home";
  const isSub = Boolean(el.selectNewFolderParent.value);
  el.newFolderLocationHint.textContent = isSub ? `Subfolder inside: ${label}` : "Location: Home (Root Library)";
  if (el.newFolderModalTitle) {
    el.newFolderModalTitle.textContent = isSub ? "Create New Subfolder" : "Create New Folder";
  }
  if (el.btnNewFolderSubmit) {
    el.btnNewFolderSubmit.textContent = isSub ? "Create Subfolder" : "Create Folder";
  }
}

async function openNewFolderModal(parentOverride = null) {
  if (!el.newFolderModal) return;
  const targetParentId = parentOverride && typeof parentOverride.id === "string"
    ? parentOverride.id
    : (state.currentFolder || "");

  if (el.inputNewFolderName) {
    el.inputNewFolderName.value = "";
    el.inputNewFolderName.removeAttribute("aria-invalid");
  }
  if (el.newFolderError) {
    el.newFolderError.hidden = true;
    el.newFolderError.textContent = "";
  }
  if (el.btnNewFolderSubmit) el.btnNewFolderSubmit.disabled = false;

  if (el.selectNewFolderParent) {
    el.selectNewFolderParent.innerHTML = `<option value="" data-path="Home">Home (Root Library)</option>`;
    if (targetParentId && parentOverride?.name) {
      const provisional = document.createElement("option");
      provisional.value = targetParentId;
      provisional.dataset.path = parentOverride.name;
      provisional.textContent = parentOverride.name;
      provisional.selected = true;
      el.selectNewFolderParent.appendChild(provisional);
    }
    el.selectNewFolderParent.value = targetParentId;
    updateNewFolderLocationHint();
  }

  if (typeof el.newFolderModal.showModal === "function") {
    if (!el.newFolderModal.open) el.newFolderModal.showModal();
  } else {
    el.newFolderModal.setAttribute("open", "");
  }
  if (el.inputNewFolderName) el.inputNewFolderName.focus();

  if (el.selectNewFolderParent) {
    try {
      const res = await fetch("/api/folders");
      if (res.ok) {
        const folders = await res.json();
        allLibraryFolders = folders;
        el.selectNewFolderParent.innerHTML = `<option value="" data-path="Home">Home (Root Library)</option>`;
        folders.forEach((f) => {
          const opt = document.createElement("option");
          opt.value = f.id;
          opt.dataset.path = f.path || f.visible_name || f.name || "";
          const prefix = f.depth > 0 ? "— ".repeat(f.depth) : "";
          opt.textContent = `${prefix}${f.visible_name || f.name || "Untitled Folder"}`;
          el.selectNewFolderParent.appendChild(opt);
        });
        el.selectNewFolderParent.value = targetParentId;
        updateNewFolderLocationHint();
      }
    } catch (err) {
      console.debug("Failed to load folders for New Folder dialog", err);
    }
  }
}

function closeNewFolderModal() {
  if (!el.newFolderModal) return;
  if (typeof el.newFolderModal.close === "function" && el.newFolderModal.open) {
    el.newFolderModal.close();
  } else {
    el.newFolderModal.removeAttribute("open");
  }
}

if (el.selectNewFolderParent) {
  el.selectNewFolderParent.addEventListener("change", updateNewFolderLocationHint);
}

if (el.inputNewFolderName) {
  el.inputNewFolderName.addEventListener("input", () => {
    el.inputNewFolderName.removeAttribute("aria-invalid");
    if (el.newFolderError) {
      el.newFolderError.hidden = true;
      el.newFolderError.textContent = "";
    }
  });
}

if (el.btnNewFolderClose) {
  el.btnNewFolderClose.addEventListener("click", closeNewFolderModal);
}

if (el.btnNewFolderCancel) {
  el.btnNewFolderCancel.addEventListener("click", closeNewFolderModal);
}

if (el.newFolderModal) {
  el.newFolderModal.addEventListener("close", () => {
    el.newFolderModal.returnValue = "";
  });

  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutsideDialog = (e) => {
      const r = el.newFolderModal.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    el.newFolderModal.addEventListener("pointerdown", (e) => {
      pressedOutside = isOutsideDialog(e);
    });
    el.newFolderModal.addEventListener("pointerup", (e) => {
      if (pressedOutside && isOutsideDialog(e)) closeNewFolderModal();
    });
  }
}

if (el.formNewFolder) {
  el.formNewFolder.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = (el.inputNewFolderName?.value || "").trim();
    if (!name) {
      if (el.inputNewFolderName) {
        el.inputNewFolderName.setAttribute("aria-invalid", "true");
        el.inputNewFolderName.focus();
      }
      if (el.newFolderError) {
        el.newFolderError.textContent = "Please enter a folder name.";
        el.newFolderError.hidden = false;
      }
      return;
    }

    const parentId = el.selectNewFolderParent ? el.selectNewFolderParent.value : (state.currentFolder || "");
    const parentLabel = el.selectNewFolderParent
      ? (el.selectNewFolderParent.options[el.selectNewFolderParent.selectedIndex]?.dataset.path || "Home")
      : "Home";

    if (el.btnNewFolderSubmit) el.btnNewFolderSubmit.disabled = true;
    try {
      const res = await fetch("/api/folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, parent_id: parentId }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        const msg = err.detail || "Failed to create folder";
        if (el.newFolderError) {
          el.newFolderError.textContent = msg;
          el.newFolderError.hidden = false;
        }
        showToast(msg, "error");
        return;
      }
      closeNewFolderModal();
      const msg = parentId ? `Subfolder "${name}" created in ${parentLabel}` : `Folder "${name}" created`;
      showToast(msg, "success");
      announceBulkStatus(msg);
      await fetchDocuments();
    } catch (err) {
      console.error("Failed to create folder", err);
      if (el.newFolderError) {
        el.newFolderError.textContent = "Network error while creating folder.";
        el.newFolderError.hidden = false;
      }
      showToast("Error creating folder", "error");
    } finally {
      if (el.btnNewFolderSubmit) el.btnNewFolderSubmit.disabled = false;
    }
  });
}

// --- Rename, Favourite, Delete (Trash) & Restore ---
let renameTargetDoc = null;

function openRenameDocModal(doc) {
  if (!el.renameDocModal || !el.inputRenameDocName) return;
  renameTargetDoc = doc;
  const isFolder = doc.type === "CollectionType";
  if (el.renameModalTitle) {
    el.renameModalTitle.textContent = isFolder ? "Rename Folder" : "Rename Document";
  }
  el.inputRenameDocName.value = doc.visible_name || "";
  if (el.renameDocError) {
    el.renameDocError.textContent = "";
    el.renameDocError.hidden = true;
  }
  if (typeof el.renameDocModal.showModal === "function") {
    if (!el.renameDocModal.open) el.renameDocModal.showModal();
  } else {
    el.renameDocModal.setAttribute("open", "");
  }
  setTimeout(() => {
    el.inputRenameDocName.focus();
    el.inputRenameDocName.select();
  }, 20);
}

function closeRenameDocModal() {
  if (!el.renameDocModal) return;
  if (typeof el.renameDocModal.close === "function" && el.renameDocModal.open) {
    el.renameDocModal.close();
  } else {
    el.renameDocModal.removeAttribute("open");
  }
  renameTargetDoc = null;
}

if (el.btnRenameDocClose) el.btnRenameDocClose.addEventListener("click", closeRenameDocModal);
if (el.btnRenameDocCancel) el.btnRenameDocCancel.addEventListener("click", closeRenameDocModal);

if (el.formRenameDoc) {
  el.formRenameDoc.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!renameTargetDoc) return;
    const newName = (el.inputRenameDocName?.value || "").trim();
    if (!newName) {
      if (el.renameDocError) {
        el.renameDocError.textContent = "Name cannot be empty.";
        el.renameDocError.hidden = false;
      }
      return;
    }
    if (el.btnRenameDocSubmit) el.btnRenameDocSubmit.disabled = true;
    try {
      const res = await fetch(`/api/documents/${encodeURIComponent(renameTargetDoc.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: newName }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        if (el.renameDocError) {
          el.renameDocError.textContent = err.detail || "Failed to rename item.";
          el.renameDocError.hidden = false;
        }
        return;
      }
      closeRenameDocModal();
      state.allDocs = [];
      showToast(`Renamed to "${newName}"`, "success");
      await fetchDocuments();
    } catch (err) {
      console.error("Failed to rename item", err);
      if (el.renameDocError) {
        el.renameDocError.textContent = "Network error while renaming.";
        el.renameDocError.hidden = false;
      }
    } finally {
      if (el.btnRenameDocSubmit) el.btnRenameDocSubmit.disabled = false;
    }
  });
}

async function toggleFavouriteDocument(doc) {
  const nextPinned = !doc.pinned;
  try {
    const res = await fetch(`/api/documents/${encodeURIComponent(doc.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pinned: nextPinned }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Failed to update favourite", "error");
      return;
    }
    state.allDocs = [];
    showToast(
      nextPinned ? `Added "${doc.visible_name}" to Favourites` : `Removed "${doc.visible_name}" from Favourites`,
      "success",
    );
    await fetchDocuments();
  } catch (err) {
    console.error("Failed to toggle favourite", err);
    showToast("Error updating favourite", "error");
  }
}

async function restoreDocument(doc) {
  try {
    const res = await fetch(`/api/documents/${encodeURIComponent(doc.id)}/restore`, {
      method: "POST",
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Failed to restore item", "error");
      return;
    }
    state.allDocs = [];
    showToast(`Restored "${doc.visible_name}"`, "success");
    await fetchDocuments();
  } catch (err) {
    console.error("Failed to restore item", err);
    showToast("Error restoring item", "error");
  }
}

// Confirmation and Document Deletion (Move to Trash)
async function confirmDeleteDocument(doc) {
  const isFolder = doc.type === "CollectionType";
  const confirmMsg = isFolder
    ? `Move folder "${doc.visible_name}" and its contents to Trash?`
    : `Move "${doc.visible_name}" to Trash?`;

  if (!confirm(confirmMsg)) return;

  try {
    const res = await fetch(`/api/documents/${doc.id}`, { method: "DELETE" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "Failed to delete item", "error");
      return;
    }
    state.allDocs = [];
    showToast(
      isFolder ? `Folder "${doc.visible_name}" moved to Trash` : `"${doc.visible_name}" moved to Trash`,
      "success",
      5000,
      { actionLabel: "Undo", onAction: () => restoreDocument(doc) },
    );
    await fetchDocuments();
  } catch (err) {
    console.error("Failed to delete item", err);
    showToast("Error deleting item", "error");
  }
}

// --- Mobile Reader Options Controller ---
function openReaderOptionsTray() {
  if (!el.readerOptionsTray || !state.currentDoc) return;

  if (el.trayReaderDarkLabel) {
    el.trayReaderDarkLabel.textContent = `Inverted Dark Mode: ${state.pageDarkMode ? "On" : "Off"}`;
  }
  if (el.trayReaderFitLabel) {
    el.trayReaderFitLabel.textContent = `Fit Mode: ${state.fitMode === "fit-width" ? "Fit Width" : "Fit Page"}`;
  }
  updateTwoPageControls();
  if (el.trayReaderExcludeLabel) {
    const isExcluded = state.currentDoc.exclude_from_search || state.currentDoc.effective_exclude;
    el.trayReaderExcludeLabel.textContent = isExcluded ? "Include in Search" : "Exclude from Search";
  }
  if (el.trayReaderConvertText) {
    const isNotebook = state.currentDoc.file_type === "notebook" || !state.currentDoc.file_type;
    el.trayReaderConvertText.style.display = isNotebook ? "flex" : "none";
  }

  el.readerOptionsTray.style.display = "flex";
  requestAnimationFrame(() => {
    el.readerOptionsTray.classList.add("active");
  });
}

function closeReaderOptionsTray() {
  if (!el.readerOptionsTray) return;
  el.readerOptionsTray.classList.remove("active");
  setTimeout(() => {
    if (!el.readerOptionsTray.classList.contains("active")) {
      el.readerOptionsTray.style.display = "none";
    }
  }, 240);
}

if (el.btnReaderMoreMobile) {
  el.btnReaderMoreMobile.addEventListener("click", openReaderOptionsTray);
}

if (el.btnReaderTypeMobile) {
  el.btnReaderTypeMobile.addEventListener("click", () => {
    if (el.btnReaderTypeToggle) el.btnReaderTypeToggle.click();
  });
}

if (el.trayReaderConvertText) {
  el.trayReaderConvertText.addEventListener("click", () => {
    closeReaderOptionsTray();
    openHandwritingModal();
  });
}

if (el.trayReaderDarkToggle) {
  el.trayReaderDarkToggle.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (el.btnPageDarkToggle) el.btnPageDarkToggle.click();
  });
}

if (el.trayReaderEpubLayout) {
  el.trayReaderEpubLayout.addEventListener("click", () => {
    closeReaderOptionsTray();
    toggleEpubLayout();
  });
}
if (el.trayReaderEpubFontDown) {
  el.trayReaderEpubFontDown.addEventListener("click", () => setEpubFontScale(state.epubFontScale - 0.1));
}
if (el.trayReaderEpubFontUp) {
  el.trayReaderEpubFontUp.addEventListener("click", () => setEpubFontScale(state.epubFontScale + 0.1));
}

if (el.trayReaderTwoPageToggle) {
  el.trayReaderTwoPageToggle.addEventListener("click", () => {
    closeReaderOptionsTray();
    toggleTwoPage();
  });
}

for (const [btn, action] of [
  [el.trayReaderBookmark, toggleBookmark],
  [el.trayReaderRtl, () => toggleViewPref("rtl")],
  [el.trayReaderCover, () => toggleViewPref("cover_alone")],
]) {
  btn?.addEventListener("click", () => {
    closeReaderOptionsTray();
    action();
  });
}

if (el.trayReaderFitToggle) {
  el.trayReaderFitToggle.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (el.btnFitToggle) el.btnFitToggle.click();
  });
}

if (el.trayReaderMove) {
  el.trayReaderMove.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (state.currentDoc) openMoveFolderModal(state.currentDoc);
  });
}

if (el.trayReaderConvert) {
  el.trayReaderConvert.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (state.currentDoc) openConverterModal(state.currentDoc.id, state.currentDoc.visible_name);
  });
}

if (el.trayReaderExclude) {
  el.trayReaderExclude.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (el.btnReaderExcludeToggle) el.btnReaderExcludeToggle.click();
  });
}

if (el.trayReaderExport) {
  el.trayReaderExport.addEventListener("click", () => {
    closeReaderOptionsTray();
    if (el.btnExportPdf) el.btnExportPdf.click();
  });
}

if (el.trayReaderClose) {
  el.trayReaderClose.addEventListener("click", closeReaderOptionsTray);
}

if (el.readerOptionsTray) {
  el.readerOptionsTray.addEventListener("click", (e) => {
    if (e.target === el.readerOptionsTray) closeReaderOptionsTray();
  });
}

// Sort Selector
if (el.selectSort) {
  el.selectSort.addEventListener("change", (e) => {
    state.currentSort = e.target.value;
    fetchDocuments();
  });
}

// --- Filter Tabs ---
el.filterTabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    el.filterTabs.forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    state.currentFilter = tab.getAttribute("data-type") || "";
    if (state.currentFilter === "trash") {
      exitSelectionMode(false);
    }
    fetchDocuments();
  });
});

// --- Reader View & Page Preloading ---
const MAX_PAGE_SVG_CACHE = 20;
const pageSvgCache = new Map();
let preloadTimer = null;
let pageRenderToken = 0;
let sidePanelTab = "toc";

async function fetchPageSvg(docId, pageIdx, darkMode) {
  const key = `${docId}_${pageIdx}_${darkMode}`;
  if (pageSvgCache.has(key)) {
    const hit = pageSvgCache.get(key);
    // Refresh recency for LRU eviction
    pageSvgCache.delete(key);
    pageSvgCache.set(key, hit);
    return hit;
  }
  const res = await fetch(`/api/documents/${docId}/pages/${pageIdx}/svg?dark=${darkMode}&v=6`);
  if (!res.ok) throw new Error("Failed to render page");
  const svg = await res.text();
  if (pageSvgCache.size >= MAX_PAGE_SVG_CACHE) {
    const oldestKey = pageSvgCache.keys().next().value;
    if (oldestKey !== undefined) pageSvgCache.delete(oldestKey);
  }
  pageSvgCache.set(key, svg);
  return svg;
}

function preloadAdjacentPages(docId, currentPageIdx, totalPages, darkMode) {
  if (!docId || totalPages <= 1) return;
  if (preloadTimer) clearTimeout(preloadTimer);

  preloadTimer = setTimeout(async () => {
    // Sequentially preload the next view, then the previous one, without flooding network/CPU.
    // In two-page mode a view is two pages.
    const step = readerStep();
    const targets = [];
    for (let i = 0; i < step; i++) targets.push(currentPageIdx + step + i);
    for (let i = step; i > 0; i--) targets.push(currentPageIdx - i);
    for (const pIdx of targets) {
      if (pIdx >= 0 && pIdx < totalPages) {
        try {
          await fetchPageSvg(docId, pIdx, darkMode);
        } catch (_) {}
      }
    }
  }, 160);
}

let scrollReaderObserver = null;
let scrollReaderCleanup = null;
function stopScrollReader() {
  scrollReaderObserver?.disconnect();
  scrollReaderObserver = null;
  scrollReaderCleanup?.();
  scrollReaderCleanup = null;
}

function startScrollReader() {
  const doc = state.currentDoc;
  const dark = state.pageDarkMode;
  const total = readerPageCount();
  const start = Math.min(state.currentPageIdx, total - 1);
  ++pageRenderToken; // Discard any pending paginated render.
  const wrapper = el.readerCanvasWrapper;
  wrapper.replaceChildren();
  let active = true;
  const urls = new Map();
  const pending = new Set();
  const nearby = new Set();
  const slots = Array.from({ length: total }, (_, i) => {
    const slot = document.createElement("div");
    slot.className = "continuous-page";
    slot.dataset.page = i;
    slot.setAttribute("aria-label", `Page ${i + 1}`);
    wrapper.appendChild(slot);
    return slot;
  });
  const load = async (slot) => {
    if (pending.has(slot) || urls.has(slot)) return;
    pending.add(slot);
    try {
      const svg = await fetchPageSvg(doc.id, Number(slot.dataset.page), dark);
      if (!active || !nearby.has(slot)) return;
      const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
      urls.set(slot, url);
      const img = document.createElement("img");
      img.alt = `Page ${Number(slot.dataset.page) + 1}`;
      img.src = url;
      slot.replaceChildren(img);
    } catch (_) {
      if (active && nearby.has(slot)) {
        const retry = document.createElement("button");
        retry.textContent = "Page unavailable — tap to retry";
        retry.onclick = () => load(slot);
        slot.replaceChildren(retry);
      }
    } finally { pending.delete(slot); }
  };
  scrollReaderObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const slot = entry.target;
      if (entry.isIntersecting) { nearby.add(slot); load(slot); }
      else {
        nearby.delete(slot);
        if (urls.has(slot)) URL.revokeObjectURL(urls.get(slot));
        urls.delete(slot);
        slot.replaceChildren();
      }
    }
  }, { root: el.readerContent, rootMargin: "100% 0px" });
  slots.forEach((slot) => scrollReaderObserver.observe(slot));
  let frame = 0;
  const updatePosition = () => {
    frame = 0;
    if (!active) return;
    const top = el.readerContent.getBoundingClientRect().top;
    const slot = slots.find((item) => item.getBoundingClientRect().bottom > top + 80);
    if (!slot) return;
    state.currentPageIdx = Number(slot.dataset.page);
    if (el.readerPageCurrent) el.readerPageCurrent.textContent = String(state.currentPageIdx + 1);
    if (el.readerPageTotal) el.readerPageTotal.textContent = String(total);
    if (el.readerScrubber) { el.readerScrubber.max = total; el.readerScrubber.value = state.currentPageIdx + 1; }
    el.btnPagePrev.disabled = state.currentPageIdx === 0;
    el.btnPageNext.disabled = state.currentPageIdx === total - 1;
  };
  const onScroll = () => { if (!frame) frame = requestAnimationFrame(updatePosition); };
  el.readerContent.addEventListener("scroll", onScroll, { passive: true });
  scrollReaderCleanup = () => {
    active = false;
    cancelAnimationFrame(frame);
    el.readerContent.removeEventListener("scroll", onScroll);
    urls.forEach((url) => URL.revokeObjectURL(url));
  };
  slots[start]?.scrollIntoView({ block: "start" });
  updatePosition();
}

function renderPages(svgTexts) {
  el.readerCanvasWrapper.innerHTML = svgTexts.join("");
  let hasTallPage = false;
  el.readerCanvasWrapper.querySelectorAll(":scope > svg").forEach((svgEl) => {
    svgEl.classList.add("reader-canvas");
    const vb = (svgEl.getAttribute("viewBox") || "").trim().split(/\s+/).map(Number);
    const w = vb.length === 4 && vb[2] > 0 ? vb[2] : Number(svgEl.getAttribute("width")) || 0;
    const h = vb.length === 4 && vb[3] > 0 ? vb[3] : Number(svgEl.getAttribute("height")) || 0;
    // Standard reMarkable portrait ratio is 4:3 (~1.33); taller SVGs are vertically scrolled infinite pages.
    if (w > 0 && h / w > 1.45) {
      svgEl.classList.add("tall-page");
      hasTallPage = true;
    }
  });
  el.readerCanvasWrapper.classList.toggle("has-tall-page", hasTallPage);
  el.readerView?.classList.toggle("has-tall-page", hasTallPage);
}

// --- Reflowable EPUB Reader ---
function docHasEpub(doc) {
  return Boolean((doc?.files || []).some((f) => (f.file_id || "").toLowerCase().endsWith(".epub")));
}

function docHasPdf(doc) {
  return Boolean((doc?.files || []).some((f) => (f.file_id || "").toLowerCase().endsWith(".pdf")));
}

function epubFractionOfChapter(chapters, index) {
  if (!Array.isArray(chapters) || chapters.length === 0 || index <= 0) return 0;
  const weights = chapters.map((c) => Math.max(Number(c.size) || 1, 1));
  const total = weights.reduce((a, b) => a + b, 0);
  if (total <= 0) return 0;
  let before = 0;
  const end = Math.min(index, weights.length);
  for (let i = 0; i < end; i++) before += weights[i];
  return before / total;
}

function epubChapterAtFraction(chapters, fraction) {
  if (!Array.isArray(chapters) || chapters.length === 0) return 0;
  const f = Math.max(0, Math.min(Number(fraction) || 0, 1));
  const weights = chapters.map((c) => Math.max(Number(c.size) || 1, 1));
  const total = weights.reduce((a, b) => a + b, 0);
  if (total <= 0) return 0;
  let acc = 0;
  for (let i = 0; i < weights.length; i++) {
    acc += weights[i] / total;
    if (f < acc) return i;
  }
  return Math.max(chapters.length - 1, 0);
}

function epubTabletPageCount(doc) {
  const active = (doc?.pages || []).filter((p) => !p.deleted).length;
  return Math.max(active, Number(doc?.page_count) || 0);
}

function epubInitialChapter(doc, chapters, storedPos = null, explicitPageIdx = null) {
  if (!Array.isArray(chapters) || chapters.length === 0) return 0;
  const pageCount = epubTabletPageCount(doc);
  if (explicitPageIdx !== null && explicitPageIdx !== undefined && !isNaN(explicitPageIdx) && pageCount > 1) {
    return epubChapterAtFraction(chapters, Number(explicitPageIdx) / pageCount);
  }
  const hasLocal = storedPos && typeof storedPos.chapter === "number" && !isNaN(storedPos.chapter);
  const localChapter = hasLocal ? Math.max(0, Math.min(storedPos.chapter, chapters.length - 1)) : 0;
  const localTime = hasLocal ? (Number(storedPos.time) || 0) : 0;
  const rawOpened = Number(doc?.last_opened) || 0;
  const tabletTime = rawOpened > 1e11 ? rawOpened / 1000 : rawOpened;
  const lastPage = Number(doc?.last_opened_page) || 0;
  if ((!hasLocal || tabletTime > localTime + 60) && pageCount > 1 && lastPage > 0) {
    return epubChapterAtFraction(chapters, lastPage / pageCount);
  }
  return localChapter;
}

function epubTabletPageForChapter(doc, chapters, chapterIdx) {
  const pageCount = epubTabletPageCount(doc);
  if (pageCount <= 1) return null;
  const frac = epubFractionOfChapter(chapters, chapterIdx);
  return Math.max(0, Math.min(pageCount - 1, Math.floor(frac * pageCount)));
}

function epubReadingCss(dark, fontScale) {
  const bg = dark ? "#18181b" : "#fbfaf7";
  const fg = dark ? "#e4e4e7" : "#1c1917";
  const link = dark ? "#93c5fd" : "#1d4ed8";
  const px = Math.round(18 * Math.min(2.0, Math.max(0.7, Number(fontScale) || 1.0)));
  return [
    `html { background: ${bg} !important; }`,
    `body { background: ${bg} !important; color: ${fg} !important; max-width: 40em; margin: 2.5em auto !important; padding: 0 1.5em 5em !important; font: ${px}px/1.65 "New York", Georgia, serif !important; overflow-wrap: break-word; }`,
    `p, li, span, div, h1, h2, h3, h4, h5, h6, blockquote, dd, dt, figcaption, td, th { color: ${fg} !important; background: transparent !important; }`,
    `a { color: ${link} !important; }`,
    `img, svg { max-width: 100% !important; height: auto !important; ${dark ? "filter: brightness(0.9);" : ""} }`,
  ].join("\n");
}

function readStoredEpubPos(docId) {
  try {
    const raw = localStorage.getItem(`rmc_epub_pos_${docId}`);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

function writeStoredEpubPos(docId, chapterIdx) {
  try {
    localStorage.setItem(
      `rmc_epub_pos_${docId}`,
      JSON.stringify({ chapter: chapterIdx, time: Date.now() / 1000 }),
    );
  } catch (_) {}
}

let epubPendingFragment = "";

function applyEpubStyles() {
  const frame = el.readerEpubFrame;
  if (!frame || !state.epubMode) return;
  try {
    const fdoc = frame.contentDocument;
    if (!fdoc) return;
    let styleEl = fdoc.getElementById("unremarkable-style");
    if (!styleEl) {
      styleEl = fdoc.createElement("style");
      styleEl.id = "unremarkable-style";
      (fdoc.head || fdoc.documentElement)?.appendChild(styleEl);
    }
    styleEl.textContent = epubReadingCss(state.pageDarkMode, state.epubFontScale);
  } catch (_) {}
}

function updateEpubControls() {
  const doc = state.currentDoc;
  const hasEpub = docHasEpub(doc);
  const hasPdf = docHasPdf(doc);
  const inEpub = Boolean(state.epubMode);
  const scalePct = `${Math.round(state.epubFontScale * 100)}%`;

  el.readerView?.classList.toggle("epub-mode", inEpub);
  if (el.readerEpubWrapper) el.readerEpubWrapper.style.display = inEpub ? "flex" : "none";
  if (el.readerCanvasWrapper) el.readerCanvasWrapper.style.display = inEpub ? "none" : "flex";
  if (el.epubFontControls) el.epubFontControls.style.display = inEpub ? "inline-flex" : "none";
  if (el.epubFontScaleLabel) el.epubFontScaleLabel.textContent = scalePct;
  if (el.trayReaderEpubFont) el.trayReaderEpubFont.style.display = inEpub ? "flex" : "none";
  if (el.trayReaderEpubFontLabel) el.trayReaderEpubFontLabel.textContent = scalePct;

  const canSwitchLayout = hasEpub && hasPdf;
  const toggleLabel = inEpub ? "Original layout" : "Reflowable";
  if (el.btnEpubLayoutToggle) {
    el.btnEpubLayoutToggle.style.display = canSwitchLayout ? "" : "none";
    el.btnEpubLayoutToggle.textContent = toggleLabel;
  }
  if (el.trayReaderEpubLayout) {
    el.trayReaderEpubLayout.style.display = canSwitchLayout ? "" : "none";
  }
  if (el.trayReaderEpubLayoutLabel) {
    el.trayReaderEpubLayoutLabel.textContent = toggleLabel;
  }
  if (el.readerPageLabel) el.readerPageLabel.textContent = inEpub ? "Chapter" : "Page";
  if (el.readerPageLabelEdit) el.readerPageLabelEdit.textContent = inEpub ? "Chapter" : "Page";
}

function setEpubFontScale(nextScale) {
  const clamped = Math.round(Math.min(2.0, Math.max(0.7, Number(nextScale) || 1.0)) * 10) / 10;
  state.epubFontScale = clamped;
  try {
    localStorage.setItem("rmc_epub_font_scale", String(clamped));
  } catch (_) {}
  updateEpubControls();
  applyEpubStyles();
}

function loadEpubChapter(chapterIdx, fragment = "", syncPosition = true) {
  const doc = state.currentDoc;
  const chapters = state.epubManifest?.chapters || [];
  if (!doc || !state.epubMode || chapters.length === 0) return false;
  const target = Math.max(0, Math.min(Number(chapterIdx) || 0, chapters.length - 1));
  state.epubChapterIdx = target;
  epubPendingFragment = fragment || "";
  const ch = chapters[target];

  if (el.readerPageCurrent) el.readerPageCurrent.textContent = String(target + 1);
  if (el.readerPageTotal) el.readerPageTotal.textContent = String(chapters.length);
  if (el.readerPageTotalEdit) el.readerPageTotalEdit.textContent = String(chapters.length);
  if (el.readerPageInput && document.activeElement !== el.readerPageInput) {
    el.readerPageInput.value = String(target + 1);
    el.readerPageInput.max = String(chapters.length);
  }
  if (el.readerScrubber) {
    el.readerScrubber.max = String(chapters.length);
    el.readerScrubber.value = String(target + 1);
    const wrap = el.readerScrubber.closest?.(".reader-scrubber-wrap");
    if (wrap) wrap.hidden = chapters.length <= 1;
  }
  if (el.btnPagePrev) el.btnPagePrev.disabled = target <= 0;
  if (el.btnPageNext) el.btnPageNext.disabled = target >= chapters.length - 1;

  if (el.readerEpubFrame) {
    el.readerEpubFrame.src = `/api/documents/${encodeURIComponent(doc.id)}/epub/item?path=${encodeURIComponent(ch.path)}`;
  }

  writeStoredEpubPos(doc.id, target);
  if (syncPosition) {
    const tabletPage = epubTabletPageForChapter(doc, chapters, target);
    if (tabletPage !== null) {
      state.currentPageIdx = tabletPage;
      saveDocumentPosition(doc.id, tabletPage);
    }
  }
  if (sidePanelTab === "toc" && isSidePanelOpen()) markCurrentChapter();
  return true;
}

async function startEpubReader(doc, explicitPageIdx = null) {
  stopScrollReader();
  const res = await fetch(`/api/documents/${encodeURIComponent(doc.id)}/epub/manifest`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const manifest = await res.json();
  if (state.currentDoc !== doc) return false;
  if (!manifest.chapters || manifest.chapters.length === 0) {
    throw new Error("EPUB has no readable chapters");
  }
  state.epubManifest = manifest;
  state.epubMode = true;
  updateEpubControls();
  const startCh = epubInitialChapter(doc, manifest.chapters, readStoredEpubPos(doc.id), explicitPageIdx);
  loadEpubChapter(startCh, "", explicitPageIdx !== null);
  return true;
}

function stopEpubReader() {
  state.epubMode = false;
  state.epubManifest = null;
  state.epubChapterIdx = 0;
  epubPendingFragment = "";
  if (el.readerEpubFrame) el.readerEpubFrame.src = "about:blank";
  updateEpubControls();
}

async function toggleEpubLayout() {
  const doc = state.currentDoc;
  if (!doc || !docHasEpub(doc)) return;
  if (state.epubMode) {
    const chapters = state.epubManifest?.chapters || [];
    const mappedPage = epubTabletPageForChapter(doc, chapters, state.epubChapterIdx);
    try {
      localStorage.setItem(`rmc_epub_layout_${doc.id}`, "pdf");
    } catch (_) {}
    stopEpubReader();
    if (mappedPage !== null) state.currentPageIdx = spreadStart(mappedPage);
    loadCurrentPage();
  } else {
    const pageCount = epubTabletPageCount(doc);
    const mappedPage = pageCount > 1 ? state.currentPageIdx : null;
    try {
      localStorage.setItem(`rmc_epub_layout_${doc.id}`, "reflow");
    } catch (_) {}
    try {
      await startEpubReader(doc, mappedPage);
    } catch (e) {
      showToast(`Couldn't open reflowable EPUB: ${e.message}`, "error");
    }
  }
}

if (el.btnEpubFontDown) el.btnEpubFontDown.addEventListener("click", () => setEpubFontScale(state.epubFontScale - 0.1));
if (el.btnEpubFontUp) el.btnEpubFontUp.addEventListener("click", () => setEpubFontScale(state.epubFontScale + 0.1));
if (el.btnEpubLayoutToggle) el.btnEpubLayoutToggle.addEventListener("click", toggleEpubLayout);

if (el.readerEpubFrame) {
  el.readerEpubFrame.addEventListener("load", () => {
    if (!state.epubMode) return;
    applyEpubStyles();
    try {
      const fdoc = el.readerEpubFrame.contentDocument;
      if (!fdoc) return;
      if (epubPendingFragment) {
        const frag = epubPendingFragment;
        epubPendingFragment = "";
        const target = fdoc.getElementById(frag) || fdoc.querySelector(`[name="${CSS.escape(frag)}"]`);
        if (target) target.scrollIntoView({ block: "start" });
      }
      fdoc.addEventListener("click", (ev) => {
        const link = ev.target?.closest?.("a[data-epub-path]");
        if (!link) return;
        const targetPath = link.getAttribute("data-epub-path") || "";
        const targetFrag = link.getAttribute("data-epub-fragment") || "";
        const chapters = state.epubManifest?.chapters || [];
        const idx = chapters.findIndex((c) => c.path === targetPath);
        if (idx >= 0) {
          ev.preventDefault();
          loadEpubChapter(idx, targetFrag);
        }
      });
      fdoc.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowLeft" || ev.key === "[") {
          ev.preventDefault();
          stepPage(-1);
        } else if (ev.key === "ArrowRight" || ev.key === "]") {
          ev.preventDefault();
          stepPage(1);
        } else if (ev.key === "-" || ev.key === "_") {
          ev.preventDefault();
          setEpubFontScale(state.epubFontScale - 0.1);
        } else if (ev.key === "=" || ev.key === "+") {
          ev.preventDefault();
          setEpubFontScale(state.epubFontScale + 0.1);
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          closeReader();
        }
      });
    } catch (_) {}
  });
}
// --- End Reflowable EPUB Reader ---

// --- Page navigation (single page or two-page spread) ---
// Every page turn (buttons, keys, tap zones, swipe, page jump) goes through goToPage/stepPage.
function readerPageCount() {
  return Math.max((state.currentDoc?.pages || []).filter((p) => !p.deleted).length, 1);
}

function readerStep() {
  return state.currentDoc?.two_page ? 2 : 1;
}

// By default ("cover page alone" on), page 1 stands alone as the front cover and spreads pair (2,3), (4,5)...
// Turning "Cover page alone" off pairs pages (1,2), (3,4)... from page 1.
function spreadStart(idx) {
  const doc = state.currentDoc;
  if (state.pageTurnMode === "scroll" || !doc?.two_page) return idx;
  const coverAlone = doc.cover_alone !== false;
  if (coverAlone) return idx <= 0 ? 0 : idx - ((idx - 1) % 2);
  return idx - (idx % 2);
}

// The pages shown for the view starting at `start`, in reading order.
function spreadPages(start) {
  const doc = state.currentDoc;
  const total = readerPageCount();
  const coverAlone = doc?.cover_alone !== false;
  const alone = state.pageTurnMode === "scroll" || !doc?.two_page || start + 1 >= total || (coverAlone && start === 0);
  return alone ? [start] : [start, start + 1];
}

// Turn by screen side (-1 = left, 1 = right). Right-to-left books read leftwards.
function stepScreen(side) {
  return stepPage(state.currentDoc?.rtl ? -side : side);
}

function goToPage(idx) {
  if (!state.currentDoc) return false;
  if (state.epubMode) {
    return loadEpubChapter(idx);
  }
  const target = spreadStart(Math.max(0, Math.min(idx, readerPageCount() - 1)));
  if (target === state.currentPageIdx) return false;
  state.currentPageIdx = target;
  if (state.pageTurnMode === "scroll" && scrollReaderObserver) {
    hideHud();
    el.readerCanvasWrapper.children[target]?.scrollIntoView({ block: "start" });
  } else loadCurrentPage();
  return true;
}

function stepPage(direction) {
  if (state.epubMode) {
    return loadEpubChapter(state.epubChapterIdx + (direction > 0 ? 1 : -1));
  }
  const shown = spreadPages(spreadStart(state.currentPageIdx));
  return goToPage(direction > 0 ? shown[shown.length - 1] + 1 : shown[0] - 1);
}

function updateTwoPageControls() {
  const doc = state.currentDoc;
  const on = Boolean(doc?.two_page);
  const rtl = Boolean(doc?.rtl);
  const cover = doc?.cover_alone !== false;
  const marked = currentBookmarkPage() !== undefined;
  el.readerView.classList.toggle("two-page", on);
  el.readerView.classList.toggle("rtl", rtl);
  if (el.readerScrubber) el.readerScrubber.dir = rtl ? "rtl" : "ltr";
  if (el.readerRtlLabel) el.readerRtlLabel.textContent = `Right-to-Left (Manga): ${rtl ? "On" : "Off"}`;
  if (el.trayReaderRtlLabel) el.trayReaderRtlLabel.textContent = `Right-to-Left (Manga): ${rtl ? "On" : "Off"}`;
  if (el.btnReaderRtl) el.btnReaderRtl.setAttribute("aria-pressed", String(rtl));
  if (el.readerCoverLabel) el.readerCoverLabel.textContent = `Cover Page Alone: ${cover ? "On" : "Off"}`;
  if (el.trayReaderCoverLabel) el.trayReaderCoverLabel.textContent = `Cover Page Alone: ${cover ? "On" : "Off"}`;
  if (el.btnReaderCover) el.btnReaderCover.setAttribute("aria-pressed", String(cover));
  if (el.btnReaderBookmark) {
    el.btnReaderBookmark.setAttribute("aria-pressed", String(marked));
    el.btnReaderBookmark.title = marked ? "Remove bookmark (B)" : "Bookmark this page (B)";
  }
  if (el.trayReaderBookmarkLabel) el.trayReaderBookmarkLabel.textContent = marked ? "Remove Bookmark" : "Bookmark This Page";
  if (el.btnTwoPageToggle) {
    el.btnTwoPageToggle.textContent = on ? "2 Pages" : "1 Page";
    el.btnTwoPageToggle.setAttribute("aria-pressed", String(on));
  }
  if (el.trayReaderTwoPageLabel) {
    el.trayReaderTwoPageLabel.textContent = `Two-Page View: ${on ? "On" : "Off"}`;
  }
}

// Reader choices are saved per book on the server (reMarkable has nowhere to keep them).
async function saveViewPrefs(doc, changes) {
  try {
    const res = await fetch(`/api/documents/${doc.id}/view`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(changes),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
  } catch (e) {
    showToast("Couldn't save this setting for the book", "error");
  }
}

function toggleViewPref(key) {
  const doc = state.currentDoc;
  if (!doc) return;
  doc[key] = !doc[key];
  updateTwoPageControls();
  state.currentPageIdx = spreadStart(state.currentPageIdx);
  loadCurrentPage();
  saveViewPrefs(doc, { [key]: doc[key] });
}

const toggleTwoPage = () => toggleViewPref("two_page");

function currentBookmarkPage() {
  const doc = state.currentDoc;
  const shown = spreadPages(spreadStart(state.currentPageIdx));
  return shown.find((i) => (doc?.bookmarks || []).includes(i));
}

function toggleBookmark() {
  const doc = state.currentDoc;
  if (!doc) return;
  const marked = currentBookmarkPage();
  const bookmarks = (doc.bookmarks || []).filter((i) => i !== marked);
  if (marked === undefined) bookmarks.push(spreadStart(state.currentPageIdx));
  doc.bookmarks = bookmarks.sort((a, b) => a - b);
  updateTwoPageControls();
  showToast(marked === undefined ? `Bookmarked page ${spreadStart(state.currentPageIdx) + 1}` : "Bookmark removed", "info", 1800);
  if (sidePanelTab === "bookmarks") renderSidePanel();
  saveViewPrefs(doc, { bookmarks: doc.bookmarks });
}

let readerRequest = 0;
let taskSourceFocus = null;

async function openReader(docId, initialPageIdx = null) {
  const request = ++readerRequest;
  const source = document.activeElement?.closest(".task-source-link");
  try {
    const res = await fetch(`/api/documents/${docId}`);
    if (!res.ok) return;
    const doc = await res.json();
    if (request !== readerRequest) return;

    state.currentDoc = doc;
    stopEpubReader();
    applyPageTurnMode(doc.page_turn_mode ?? localStorage.getItem("rmc_page_turn_mode") ?? "both", false);
    state.pageDarkMode = doc.page_dark_mode ?? true;
    applyFitMode(doc.fit_mode ?? "fit-page");
    // Determine effective starting page: resume at doc.last_opened_page if not explicitly specified
    let startingPage = 0;
    if (initialPageIdx !== null && initialPageIdx !== undefined && !isNaN(initialPageIdx)) {
      startingPage = initialPageIdx;
    } else if (doc.last_opened_page !== undefined && doc.last_opened_page !== null && !isNaN(doc.last_opened_page)) {
      startingPage = doc.last_opened_page;
    }
    const maxPage = (doc.pages && doc.pages.length > 0) ? doc.pages.length - 1 : (doc.page_count ? doc.page_count - 1 : 0);
    startingPage = Math.max(0, Math.min(startingPage, maxPage));

    startingPage = spreadStart(startingPage);
    state.currentPageIdx = startingPage;
    state.currentDoc._savedPageIdx = startingPage;
    el.readerTitle.textContent = doc.visible_name;
    if (el.btnReaderConvertText) {
      const isNotebook = doc.file_type === "notebook" || !doc.file_type;
      el.btnReaderConvertText.style.display = isNotebook ? "" : "none";
    }
    updateTwoPageControls();

    updateReaderExclusionState();
    if (el.btnReaderOpenTab) {
      el.btnReaderOpenTab.href = `/?read=${docId}&page=${startingPage}`;
    }
    el.readerView.style.display = "flex";
    if (state.currentView === "tasks") {
      taskSourceFocus = source || taskSourceFocus;
      el.btnReaderClose.focus({ preventScroll: true });
    }
    updatePageDarkToggle();
    try {
      const url = new URL(window.location.href);
      const fromTasks = state.currentView === "tasks" && !url.searchParams.has("read") && !url.searchParams.has("doc");
      url.searchParams.set("read", docId);
      if (startingPage > 0) url.searchParams.set("page", startingPage);
      else url.searchParams.delete("page");
      if (fromTasks) history.pushState({ fromTasks: true, docId, pageIdx: startingPage }, "", url);
      else history.replaceState({ ...history.state, docId, pageIdx: startingPage }, "", url);
    } catch (_) {}

    const savedLayout = localStorage.getItem(`rmc_epub_layout_${docId}`) || "reflow";
    if (docHasEpub(doc) && (savedLayout !== "pdf" || !docHasPdf(doc))) {
      try {
        await startEpubReader(doc, initialPageIdx);
        return;
      } catch (e) {
        if (!docHasPdf(doc)) {
          el.readerCanvasWrapper.innerHTML = `<div style="color: var(--danger); padding: 2rem; text-align: center;">Could not open EPUB: ${escapeHtml(e.message)}</div>`;
          return;
        }
      }
    }
    updateEpubControls();
    loadCurrentPage();
  } catch (e) {
    console.error("Failed to open document", e);
  }
}

function saveDocumentPosition(docId, pageIdx) {
  if (!docId || pageIdx === undefined || pageIdx === null || isNaN(pageIdx)) return;
  if (state.currentDoc && state.currentDoc.id === docId && state.currentDoc._savedPageIdx === pageIdx) {
    return;
  }
  if (state.currentDoc && state.currentDoc.id === docId) {
    state.currentDoc._savedPageIdx = pageIdx;
  }
  const payload = JSON.stringify({ page_idx: pageIdx });
  try {
    fetch(`/api/documents/${docId}/position`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: payload,
      keepalive: true,
    }).catch((e) => console.debug("Failed saving document position:", e));
  } catch (e) {
    console.debug("Failed initiating position save:", e);
  }
}

function handlePageUnload() {
  if (state.currentDoc) {
    saveDocumentPosition(state.currentDoc.id, state.currentPageIdx || 0);
  }
}
window.addEventListener("pagehide", handlePageUnload);
window.addEventListener("beforeunload", handlePageUnload);

function updateReaderExclusionState() {
  if (!state.currentDoc) return;
  const isExcluded = state.currentDoc.exclude_from_search || state.currentDoc.effective_exclude;
  if (el.btnReaderExcludeToggle) {
    el.btnReaderExcludeToggle.innerHTML = `
      ${isExcluded ? ICONS.check : ICONS.exclude}
      <span>${isExcluded ? "Include in Search & Tasks" : "Exclude from Search & Tasks"}</span>
    `;
  }
  if (el.trayReaderExcludeLabel) {
    el.trayReaderExcludeLabel.textContent = isExcluded ? "Include in Search & Tasks" : "Exclude from Search & Tasks";
  }
}

if (el.btnReaderMoreDesktop) {
  el.btnReaderMoreDesktop.addEventListener("click", (e) => {
    e.stopPropagation();
    if (el.readerMoreMenuDesktop) {
      const isOpen = el.readerMoreMenuDesktop.style.display === "flex" || el.readerMoreMenuDesktop.style.display === "block";
      el.readerMoreMenuDesktop.style.display = isOpen ? "none" : "flex";
      if (!isOpen) positionDropdownInViewport(el.readerMoreMenuDesktop);
    }
  });
}

el.btnReaderExcludeToggle.addEventListener("click", async () => {
  if (!state.currentDoc) return;
  if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
  try {
    const res = await fetch(`/api/documents/${state.currentDoc.id}/indexing-toggle`, { method: "POST" });
    if (res.ok) {
      state.currentDoc.exclude_from_search = !state.currentDoc.exclude_from_search;
      state.currentDoc.effective_exclude = state.currentDoc.exclude_from_search;
      updateReaderExclusionState();
      fetchDocuments();
    }
  } catch (e) {
    console.error("Failed to toggle exclusion", e);
  }
});

if (el.btnReaderMove) {
  el.btnReaderMove.addEventListener("click", () => {
    if (!state.currentDoc) return;
    if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
    openMoveFolderModal(state.currentDoc);
  });
}

el.btnReaderConvert.addEventListener("click", () => {
  if (!state.currentDoc) return;
  if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
  openConverterModal(state.currentDoc.id, state.currentDoc.visible_name);
});

function closeReader(updateHistory = true) {
  ++readerRequest;
  closeHandwritingModal();
  stopScrollReader();
  stopEpubReader();
  pageSvgCache.clear();
  if (state.currentDoc) {
    const docId = state.currentDoc.id;
    const pageIdx = state.currentPageIdx || 0;
    state.currentDoc.last_opened_page = pageIdx;
    if (Array.isArray(state.allDocs)) {
      const item = state.allDocs.find((d) => d.id === docId);
      if (item) item.last_opened_page = pageIdx;
    }
    saveDocumentPosition(docId, pageIdx);
  }
  closePageJumpInput(false);
  resetZoom(false);
  if (el.readerSidePanel) el.readerSidePanel.style.display = "none";
  el.btnReaderContents?.classList.remove("active");
  if (state.isFullscreen) {
    toggleFullscreenMode(false);
  }
  if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
  el.readerView.style.display = "none";
  if (el.readerTypingPane) el.readerTypingPane.style.display = "none";
  if (el.btnReaderTypeToggle) {
    el.btnReaderTypeToggle.classList.remove("active");
    el.btnReaderTypeToggle.textContent = "⌨ Type";
  }
  state.currentDoc = null;
  if (taskSourceFocus?.isConnected) taskSourceFocus.focus({ preventScroll: true });
  taskSourceFocus = null;
  applyPageTurnMode(localStorage.getItem("rmc_page_turn_mode") || "both", false);
  // Reading moved the bookmark: refresh the shelf once the position save has landed.
  setTimeout(renderContinueShelf, 400);
  if (!updateHistory) return;
  if (state.currentView === "tasks" && history.state?.fromTasks) {
    history.back();
    return;
  }
  try {
    const url = new URL(window.location.href);
    url.searchParams.delete("read");
    url.searchParams.delete("page");
    url.searchParams.delete("doc");
    window.history.replaceState({}, "", url.pathname + (url.search ? url.search : ""));
  } catch (_) {}
}

el.btnReaderClose.addEventListener("click", () => {
  if (state.isFullscreen) {
    toggleFullscreenMode(false);
  } else {
    closeReader();
  }
});

async function loadCurrentPage() {
  if (!state.currentDoc) return;
  if (state.isFullscreen) hideHud();
  resetZoom(false);
  stopScrollReader();
  el.readerView.classList.toggle("continuous-scroll", state.pageTurnMode === "scroll");
  if (state.pageTurnMode === "scroll") {
    startScrollReader();
    return;
  }
  if (el.readerContent) {
    el.readerContent.scrollTop = 0;
    el.readerContent.scrollLeft = 0;
  }
  const doc = state.currentDoc;
  const totalPages = readerPageCount();
  const pageIdx = spreadStart(Math.min(state.currentPageIdx, totalPages - 1));
  state.currentPageIdx = pageIdx;
  const pageIdxs = spreadPages(pageIdx);
  const token = ++pageRenderToken;
  updateTwoPageControls();
  if (el.readerScrubber) {
    el.readerScrubber.max = String(totalPages);
    el.readerScrubber.value = String(pageIdx + 1);
    el.readerScrubber.closest(".reader-scrubber-wrap").hidden = totalPages <= 1;
  }
  if (sidePanelTab === "toc" && el.readerSidePanel?.style.display !== "none") markCurrentChapter();

  if (el.readerPageCurrent && el.readerPageTotal) {
    el.readerPageCurrent.textContent = pageIdxs.map((i) => i + 1).join("–");
    el.readerPageTotal.textContent = String(totalPages);
    if (el.readerPageTotalEdit) el.readerPageTotalEdit.textContent = String(totalPages);
    if (el.readerPageInput && document.activeElement !== el.readerPageInput) {
      el.readerPageInput.value = String(pageIdx + 1);
      el.readerPageInput.max = String(totalPages);
    }
  } else if (el.readerPageIndicator) {
    el.readerPageIndicator.textContent = `Page ${pageIdxs.map((i) => i + 1).join("–")} of ${totalPages}`;
  }
  const atStart = pageIdx <= 0;
  const atEnd = pageIdxs[pageIdxs.length - 1] >= totalPages - 1;
  // The chevrons are screen sides: in a right-to-left book the left one goes forward.
  el.btnPagePrev.disabled = doc.rtl ? atEnd : atStart;
  el.btnPageNext.disabled = doc.rtl ? atStart : atEnd;

  if (state.isFullscreen) {
    hideHud();
  }

  if (el.btnReaderOpenTab) {
    el.btnReaderOpenTab.href = `/?read=${state.currentDoc.id}&page=${pageIdx}`;
  }

  try {
    const url = new URL(window.location.href);
    if (url.searchParams.get("read") === state.currentDoc.id) {
      if (pageIdx > 0) url.searchParams.set("page", pageIdx);
      else url.searchParams.delete("page");
      window.history.replaceState({ ...history.state, docId: state.currentDoc.id, pageIdx }, "", url.toString());
    }
  } catch (_) {}

  const dark = state.pageDarkMode;
  const cached = pageIdxs.every((i) => pageSvgCache.has(`${doc.id}_${i}_${dark}`));
  if (!cached) {
    // Pre-load / loading indicator feedback in navigation pill & canvas
    if (el.readerPageSpinner) el.readerPageSpinner.style.display = "inline-flex";
    if (el.readerCanvasWrapper) el.readerCanvasWrapper.classList.add("is-page-loading");
    if (state.isFullscreen && el.readerNav) {
      el.readerNav.classList.remove("flash-visible");
    }
    if (!el.readerCanvasWrapper.querySelector("svg")) {
      el.readerCanvasWrapper.innerHTML = `
        <div style="color: var(--text-muted); padding: 3rem; text-align: center;">Loading page...</div>
      `;
    }
  }

  try {
    const svgs = await Promise.all(pageIdxs.map((i) => fetchPageSvg(doc.id, i, dark)));
    // A newer page turn started while this one loaded: let it draw instead.
    if (token !== pageRenderToken || state.currentDoc !== doc) return;
    // Right-to-left spreads put the first page on the right.
    renderPages(doc.rtl ? svgs.slice().reverse() : svgs);
    preloadAdjacentPages(doc.id, pageIdx, totalPages, dark);
  } catch (e) {
    if (token !== pageRenderToken) return;
    el.readerCanvasWrapper.innerHTML = `
      <div style="color: var(--danger); padding: 2rem; text-align: center;">Error loading page: ${escapeHtml(e.message)}</div>
    `;
  } finally {
    if (token === pageRenderToken) {
      if (el.readerPageSpinner) el.readerPageSpinner.style.display = "none";
      if (el.readerCanvasWrapper) el.readerCanvasWrapper.classList.remove("is-page-loading");
    }
  }
}

// --- Reader Page Jump Controller ---
function openPageJumpInput() {
  if (!state.currentDoc) return;
  const totalPages = state.epubMode
    ? Math.max((state.epubManifest?.chapters || []).length, 1)
    : Math.max((state.currentDoc.pages || []).filter((p) => !p.deleted).length, 1);
  const currentIdx = state.epubMode ? state.epubChapterIdx : state.currentPageIdx;

  if (!el.readerPageDisplay || !el.readerPageJumpForm || !el.readerPageInput) return;

  el.readerNav?.classList.add("is-editing");
  el.readerPageDisplay.style.display = "none";
  el.readerPageJumpForm.style.display = "inline-flex";
  el.readerPageInput.value = String(currentIdx + 1);
  el.readerPageInput.max = String(totalPages);
  if (el.readerPageTotalEdit) el.readerPageTotalEdit.textContent = String(totalPages);

  setTimeout(() => {
    el.readerPageInput.focus();
    el.readerPageInput.select();
  }, 10);
}

function closePageJumpInput(applyJump = false) {
  if (!el.readerPageDisplay || !el.readerPageJumpForm || !el.readerPageInput) return;
  if (el.readerPageJumpForm.style.display === "none") return;

  if (applyJump && state.currentDoc) {
    const val = parseInt(el.readerPageInput.value, 10);
    if (!isNaN(val)) goToPage(val - 1);
  }

  el.readerPageJumpForm.style.display = "none";
  el.readerPageDisplay.style.display = "inline-flex";
  el.readerNav?.classList.remove("is-editing");
  el.readerPageInput.value = String((state.epubMode ? state.epubChapterIdx : state.currentPageIdx) + 1);
}

if (el.readerPageIndicator) {
  el.readerPageIndicator.addEventListener("click", (e) => {
    if (e.target.closest("#reader-page-jump-form")) return;
    openPageJumpInput();
  });
  el.readerPageIndicator.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && el.readerPageJumpForm?.style.display === "none") {
      e.preventDefault();
      openPageJumpInput();
    }
  });
}

if (el.readerPageInput) {
  el.readerPageInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      closePageJumpInput(true);
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closePageJumpInput(false);
    }
  });

  el.readerPageInput.addEventListener("blur", () => {
    closePageJumpInput(true);
  });
}

el.btnPagePrev.addEventListener("click", () => stepScreen(-1));
el.btnPageNext.addEventListener("click", () => stepScreen(1));
if (el.btnTwoPageToggle) el.btnTwoPageToggle.addEventListener("click", toggleTwoPage);
el.btnReaderBookmark?.addEventListener("click", toggleBookmark);
for (const [btn, key] of [[el.btnReaderRtl, "rtl"], [el.btnReaderCover, "cover_alone"]]) {
  btn?.addEventListener("click", () => {
    if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
    toggleViewPref(key);
  });
}

// --- Contents panel: table of contents, bookmarks, highlights ---
function isSidePanelOpen() {
  return el.readerSidePanel && el.readerSidePanel.style.display !== "none";
}

function toggleSidePanel(open = !isSidePanelOpen(), tab = null) {
  if (!el.readerSidePanel || !state.currentDoc) return;
  if (tab) sidePanelTab = tab;
  const header = document.getElementById("reader-header");
  const headerBottom = header && !state.isFullscreen ? header.getBoundingClientRect().bottom : 0;
  el.readerSidePanel.style.setProperty("--side-panel-top", `${Math.max(headerBottom, 0) + 12}px`);
  el.readerSidePanel.style.display = open ? "flex" : "none";
  el.btnReaderContents?.setAttribute("aria-expanded", String(open));
  el.btnReaderContents?.classList.toggle("active", open);
  if (open) renderSidePanel();
}

// Table of contents and highlights are fetched once per opened book.
async function loadReadingAid(doc, kind) {
  const key = `_${kind}`;
  if (!doc[key]) {
    doc[key] = fetch(`/api/documents/${doc.id}/${kind}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((data) => data[kind])
      .catch((e) => {
        doc[key] = null;
        throw e;
      });
  }
  return doc[key];
}

function sideItem(page, labelHtml, extraClass = "") {
  return `<button class="side-item ${extraClass}" data-page="${page}">${labelHtml}<span class="side-item-page">${page + 1}</span></button>`;
}

function markCurrentChapter() {
  const items = el.sidePanelBody?.querySelectorAll(".side-item[data-toc]") || [];
  let current = null;
  if (state.epubMode) {
    for (const item of items) {
      if (Number(item.dataset.chapter) === state.epubChapterIdx) {
        current = item;
        break;
      }
      if (Number(item.dataset.chapter) <= state.epubChapterIdx) current = item;
    }
  } else {
    for (const item of items) {
      if (Number(item.dataset.page) <= state.currentPageIdx) current = item;
    }
  }
  items.forEach((item) => {
    item.classList.toggle("current", item === current);
    if (item === current) item.setAttribute("aria-current", "true");
    else item.removeAttribute("aria-current");
  });
}

async function renderSidePanel() {
  const doc = state.currentDoc;
  if (!doc || !el.sidePanelBody) return;
  const tab = sidePanelTab;
  el.readerSidePanel.querySelectorAll("[data-side-tab]").forEach((b) => {
    const active = b.dataset.sideTab === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  const body = el.sidePanelBody;
  const empty = (msg) => `<p class="side-empty">${msg}</p>`;

  if (tab === "bookmarks") {
    const marks = doc.bookmarks || [];
    body.innerHTML =
      `<button class="btn btn-sm side-action" id="btn-side-bookmark">${currentBookmarkPage() === undefined ? "Bookmark this page" : "Remove bookmark here"}</button>` +
      (marks.length
        ? marks.map((p) => sideItem(p, `<span class="side-item-text">Page ${p + 1}</span>`)).join("")
        : empty("No bookmarks yet. Press B or tap the bookmark button to mark a page."));
    body.querySelector("#btn-side-bookmark")?.addEventListener("click", toggleBookmark);
    return;
  }

  body.innerHTML = empty("Loading…");
  try {
    if (tab === "toc") {
      if (state.epubMode && state.epubManifest) {
        const entries = (state.epubManifest.toc && state.epubManifest.toc.length > 0)
          ? state.epubManifest.toc
          : (state.epubManifest.chapters || []).map((c) => ({
              title: c.title,
              chapter: c.index,
              fragment: "",
              level: 1,
            }));
        body.innerHTML = entries.length
          ? entries
              .map(
                (t) =>
                  `<button class="side-item" data-toc data-chapter="${t.chapter}" data-fragment="${escapeHtml(t.fragment || "")}"><span class="side-item-text" style="padding-left:${((t.level || 1) - 1) * 0.9}rem">${escapeHtml(t.title)}</span><span class="side-item-page">${t.chapter + 1}</span></button>`,
              )
              .join("")
          : empty("This book has no table of contents.");
        markCurrentChapter();
        body.querySelector(".side-item.current")?.scrollIntoView({ block: "center" });
        return;
      }
      const toc = await loadReadingAid(doc, "toc");
      if (sidePanelTab !== tab || state.currentDoc !== doc) return;
      body.innerHTML = toc.length
        ? toc
            .map((t) =>
              sideItem(t.page, `<span class="side-item-text" style="padding-left:${(t.level - 1) * 0.9}rem">${escapeHtml(t.title)}</span>`).replace(
                "<button ",
                "<button data-toc ",
              ),
            )
            .join("")
        : empty(doc.file_type === "notebook" ? "Notebooks don't have a table of contents. Use bookmarks to mark pages." : "This book has no table of contents.");
      markCurrentChapter();
      body.querySelector(".side-item.current")?.scrollIntoView({ block: "center" });
    } else {
      const highlights = await loadReadingAid(doc, "highlights");
      if (sidePanelTab !== tab || state.currentDoc !== doc) return;
      body.innerHTML = highlights.length
        ? `<a class="btn btn-sm side-action" href="/api/documents/${doc.id}/highlights?format=md" download>Export as Markdown</a>` +
          highlights
            .map((h) => sideItem(h.page, `<span class="side-item-text side-highlight" style="border-color:${escapeHtml(h.color)}">${escapeHtml(h.text)}</span>`))
            .join("")
        : empty("Nothing highlighted in this book yet. Highlights made on the tablet appear here after a sync.");
    }
  } catch (e) {
    if (sidePanelTab === tab) body.innerHTML = empty(`Couldn't load: ${escapeHtml(e.message)}`);
  }
}

el.readerSidePanel?.addEventListener("click", (e) => {
  const tabBtn = e.target.closest("[data-side-tab]");
  if (tabBtn) {
    sidePanelTab = tabBtn.dataset.sideTab;
    renderSidePanel();
    return;
  }
  const item = e.target.closest(".side-item");
  if (item) {
    if (state.epubMode && item.dataset.chapter !== undefined) {
      loadEpubChapter(Number(item.dataset.chapter), item.dataset.fragment || "");
    } else {
      goToPage(Number(item.dataset.page));
    }
    // On narrow screens the panel covers the page, so get out of the way.
    if (window.matchMedia("(max-width: 768px)").matches) toggleSidePanel(false);
  }
});
el.btnSidePanelClose?.addEventListener("click", () => toggleSidePanel(false));
el.btnReaderContents?.addEventListener("click", () => toggleSidePanel());
el.btnReaderContentsMobile?.addEventListener("click", () => toggleSidePanel());

// --- Page scrubber: drag to preview a page number (and chapter), release to jump ---
function chapterFor(pageIdx) {
  const toc = Array.isArray(state.currentDoc?._tocResolved) ? state.currentDoc._tocResolved : [];
  let title = "";
  for (const t of toc) if (t.page <= pageIdx) title = t.title;
  return title;
}

if (el.readerScrubber) {
  el.readerScrubber.addEventListener("pointerdown", () => {
    const doc = state.currentDoc;
    if (doc && !doc._tocResolved) {
      loadReadingAid(doc, "toc").then((toc) => (doc._tocResolved = toc)).catch(() => {});
    }
  });
  el.readerScrubber.addEventListener("input", () => {
    const num = Number(el.readerScrubber.value);
    const bubble = el.readerScrubberBubble;
    if (state.epubMode && state.epubManifest) {
      const ch = state.epubManifest.chapters[num - 1];
      bubble.textContent = ch?.title ? `Chapter ${num} · ${ch.title}` : `Chapter ${num}`;
    } else {
      const chapter = chapterFor(num - 1);
      bubble.textContent = chapter ? `Page ${num} · ${chapter}` : `Page ${num}`;
    }
    bubble.hidden = false;
    const max = Number(el.readerScrubber.max) || 1;
    let frac = max > 1 ? (num - 1) / (max - 1) : 0;
    if (el.readerScrubber.dir === "rtl") frac = 1 - frac;
    bubble.style.left = `${frac * 100}%`;
  });
  el.readerScrubber.addEventListener("change", () => {
    el.readerScrubberBubble.hidden = true;
    goToPage(Number(el.readerScrubber.value) - 1);
  });
  el.readerScrubber.addEventListener("blur", () => (el.readerScrubberBubble.hidden = true));
}

function applyFitMode(mode) {
  state.fitMode = mode;
  el.readerView.classList.toggle("fit-page", mode === "fit-page");
  el.readerView.classList.toggle("fit-width", mode === "fit-width");
  el.btnFitToggle.textContent = mode === "fit-page" ? "Fit Width" : "Fit Page";
}

el.btnFitToggle.addEventListener("click", () => {
  resetZoom(false);
  applyFitMode(state.fitMode === "fit-page" ? "fit-width" : "fit-page");
  if (state.currentDoc) {
    state.currentDoc.fit_mode = state.fitMode;
    saveViewPrefs(state.currentDoc, { fit_mode: state.fitMode });
  }
});

for (const form of document.querySelectorAll(".file-reading-form")) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!state.currentDoc) return;
    applyPageTurnMode(form.querySelector("select").value);
    if (el.readerMoreMenuDesktop) el.readerMoreMenuDesktop.style.display = "none";
    closeReaderOptionsTray();
  });
}

// Document Dark Mode Toggle
function updatePageDarkToggle() {
  el.btnPageDarkToggle.textContent = state.pageDarkMode ? "Dark: On" : "Dark: Off";
  el.readerView.setAttribute("data-page-theme", state.pageDarkMode ? "dark" : "light");
}

el.btnPageDarkToggle.addEventListener("click", () => {
  state.pageDarkMode = !state.pageDarkMode;
  if (state.currentDoc) {
    state.currentDoc.page_dark_mode = state.pageDarkMode;
    saveViewPrefs(state.currentDoc, { page_dark_mode: state.pageDarkMode });
  }
  updatePageDarkToggle();
  if (state.epubMode) {
    applyEpubStyles();
  } else {
    loadCurrentPage();
  }
});

// PDF Export
el.btnExportPdf.addEventListener("click", () => {
  if (!state.currentDoc) return;
  const url = `/api/documents/${state.currentDoc.id}/export/pdf?dark=${state.pageDarkMode}`;
  window.open(url, "_blank");
});

// --- Fullscreen Reading Mode Controller ---
function flashPageIndicator() {
  if (!state.isFullscreen || !el.readerNav) return;
  el.readerNav.classList.add("flash-visible");
  if (state.pageIndicatorTimeout) clearTimeout(state.pageIndicatorTimeout);
  state.pageIndicatorTimeout = setTimeout(() => {
    if (el.readerNav) el.readerNav.classList.remove("flash-visible");
  }, 1800);
}

function toggleFullscreenMode(forceState = null) {
  const next = forceState !== null ? forceState : !state.isFullscreen;
  state.isFullscreen = next;
  resetZoom(false);

  if (state.isFullscreen) {
    el.readerView.classList.add("is-fullscreen");
    el.readerView.classList.remove("show-hud");
    if (el.readerClickZones) el.readerClickZones.style.display = "flex";

    try {
      if (!document.fullscreenElement && el.readerView.requestFullscreen) {
        el.readerView.requestFullscreen().catch(() => {});
      }
    } catch (_) {}

    hideHud();
  } else {
    el.readerView.classList.remove("is-fullscreen", "show-hud");
    if (el.readerNav) el.readerNav.classList.remove("flash-visible");
    if (el.readerClickZones) el.readerClickZones.style.display = "none";

    try {
      if (document.fullscreenElement && document.exitFullscreen) {
        document.exitFullscreen().catch(() => {});
      }
    } catch (_) {}

    if (state.hudTimeout) {
      clearTimeout(state.hudTimeout);
      state.hudTimeout = null;
    }
  }

  if (el.btnFullscreenLabel) {
    el.btnFullscreenLabel.textContent = state.isFullscreen ? "Exit Fullscreen" : "Fullscreen";
  }
  if (el.trayReaderFullscreenLabel) {
    el.trayReaderFullscreenLabel.textContent = state.isFullscreen ? "Exit Fullscreen" : "Fullscreen Reading Mode";
  }
  if (el.btnReaderCloseText) {
    el.btnReaderCloseText.textContent = state.isFullscreen ? "Exit Fullscreen" : "Library";
  }
}

function hideHud() {
  el.readerView.classList.remove("show-hud");
  el.readerNav?.classList.remove("flash-visible");
  if (state.hudTimeout) clearTimeout(state.hudTimeout);
  state.hudTimeout = null;
}

function showHud() {
  if (!state.isFullscreen) return;
  el.readerView.classList.add("show-hud");
  scheduleHudHide();
}

function scheduleHudHide() {
  if (state.hudTimeout) clearTimeout(state.hudTimeout);
  state.hudTimeout = setTimeout(() => {
    if (state.isFullscreen && el.readerView) {
      hideHud();
    }
  }, 3000);
}

function toggleHud() {
  if (!state.isFullscreen) return;
  if (el.readerView.classList.contains("show-hud")) {
    hideHud();
  } else {
    showHud();
  }
}

if (el.btnReaderFullscreen) {
  el.btnReaderFullscreen.addEventListener("click", () => toggleFullscreenMode());
}

if (el.btnReaderFullscreenMobile) {
  el.btnReaderFullscreenMobile.addEventListener("click", () => toggleFullscreenMode());
}

if (el.trayReaderFullscreen) {
  el.trayReaderFullscreen.addEventListener("click", () => {
    closeReaderOptionsTray();
    toggleFullscreenMode();
  });
}

// Only this explicit control can reveal fullscreen controls; page gestures cannot.
const readerMenuTrigger = document.getElementById("reader-menu-trigger");
if (readerMenuTrigger) {
  let tap = null;
  readerMenuTrigger.addEventListener("pointerdown", (e) => {
    tap = e.isPrimary && e.button === 0 ? { x: e.clientX, y: e.clientY } : null;
  });
  readerMenuTrigger.addEventListener("pointermove", (e) => {
    if (tap && Math.hypot(e.clientX - tap.x, e.clientY - tap.y) > 8) tap = null;
  });
  readerMenuTrigger.addEventListener("pointercancel", () => { tap = null; });
  readerMenuTrigger.addEventListener("click", (e) => {
    e.stopPropagation();
    if (e.detail === 0 || (tap && Math.hypot(e.clientX - tap.x, e.clientY - tap.y) <= 8)) showHud();
    tap = null;
  });
}

for (const [zone, direction] of [[el.zonePrev, -1], [el.zoneNext, 1], [el.zoneCenter, 0]]) {
  if (!zone) continue;
  zone.addEventListener("click", (e) => {
    e.stopPropagation();
    if (readerZoomState.hasMoved || readerZoomState.scale > 1.05) return;
    if (e.clientY < el.readerView.getBoundingClientRect().top + 60) return;
    if (direction && (state.pageTurnMode === "tap" || state.pageTurnMode === "both")) {
      stepScreen(direction);
    }
  });
}

document.addEventListener("fullscreenchange", () => {
  if (!document.fullscreenElement && state.isFullscreen) {
    toggleFullscreenMode(false);
  }
});

// --- Reader Pinch-to-Zoom & Pan Controller ---
const readerZoomState = {
  scale: 1,
  minScale: 1,
  maxScale: 4.5,
  translateX: 0,
  translateY: 0,
  isPinching: false,
  isPanning: false,
  initialDistance: 0,
  initialScale: 1,
  initialTranslateX: 0,
  initialTranslateY: 0,
  pinchCenterX: 0,
  pinchCenterY: 0,
  lastTouchX: 0,
  lastTouchY: 0,
  touchStartX: 0,
  touchStartY: 0,
  swipeDeltaX: 0,
  swipeDeltaY: 0,
  gestureAxis: null,
  touchStartScrollTop: 0,
  lastTapTime: 0,
  hasMoved: false,
};

function applyZoomTransform(animate = false) {
  if (!el.readerCanvasWrapper) return;
  if (animate) {
    el.readerCanvasWrapper.style.transition = "transform 0.22s cubic-bezier(0.16, 1, 0.3, 1)";
  } else {
    el.readerCanvasWrapper.style.transition = "none";
  }

  if (
    readerZoomState.scale <= 1.01 &&
    Math.abs(readerZoomState.translateX) < 1 &&
    Math.abs(readerZoomState.translateY) < 1
  ) {
    el.readerCanvasWrapper.style.transform = "none";
    if (el.readerClickZones) {
      el.readerClickZones.style.pointerEvents = state.isFullscreen ? "auto" : "none";
    }
  } else {
    el.readerCanvasWrapper.style.transform = `translate3d(${readerZoomState.translateX}px, ${readerZoomState.translateY}px, 0) scale(${readerZoomState.scale})`;
    if (el.readerClickZones) {
      el.readerClickZones.style.pointerEvents = "none";
    }
  }
}

function clampPanBounds() {
  if (!el.readerCanvasWrapper || !el.readerContent) return;
  const contentRect = el.readerContent.getBoundingClientRect();
  const wrapperRect = el.readerCanvasWrapper.getBoundingClientRect();

  const scaledWidth = (wrapperRect.width / (readerZoomState.scale || 1)) * readerZoomState.scale;
  const scaledHeight = (wrapperRect.height / (readerZoomState.scale || 1)) * readerZoomState.scale;

  const maxPanX = Math.max(0, (scaledWidth - contentRect.width) / 2 + 60);
  const maxPanY = Math.max(0, (scaledHeight - contentRect.height) / 2 + 60);

  readerZoomState.translateX = Math.max(-maxPanX, Math.min(readerZoomState.translateX, maxPanX));
  readerZoomState.translateY = Math.max(-maxPanY, Math.min(readerZoomState.translateY, maxPanY));
}

function resetZoom(animate = true) {
  readerZoomState.scale = 1;
  readerZoomState.translateX = 0;
  readerZoomState.translateY = 0;
  readerZoomState.isPinching = false;
  readerZoomState.isPanning = false;
  applyZoomTransform(animate);

  if (el.readerClickZones) {
    el.readerClickZones.style.pointerEvents = state.isFullscreen ? "auto" : "none";
  }

  if (el.readerContent && state.pageTurnMode !== "scroll") {
    el.readerContent.scrollTop = 0;
    el.readerContent.scrollLeft = 0;
  }
}

function zoomTo(targetScale, clientX, clientY, animate = true) {
  if (!el.readerContent || !el.readerCanvasWrapper) return;
  const contentRect = el.readerContent.getBoundingClientRect();
  const rectCenter = {
    x: contentRect.left + contentRect.width / 2,
    y: contentRect.top + contentRect.height / 2,
  };

  const oldScale = readerZoomState.scale;
  const newScale = Math.min(
    Math.max(targetScale, readerZoomState.minScale),
    readerZoomState.maxScale
  );

  if (newScale <= 1.05) {
    resetZoom(animate);
    return;
  }

  const focalX = (clientX !== undefined ? clientX : rectCenter.x) - rectCenter.x;
  const focalY = (clientY !== undefined ? clientY : rectCenter.y) - rectCenter.y;

  const scaleRatio = newScale / oldScale;
  readerZoomState.translateX = (readerZoomState.translateX - focalX) * scaleRatio + focalX;
  readerZoomState.translateY = (readerZoomState.translateY - focalY) * scaleRatio + focalY;
  readerZoomState.scale = newScale;

  clampPanBounds();
  applyZoomTransform(animate);
}

if (el.readerContent) {
  el.readerContent.addEventListener(
    "touchstart",
    (e) => {
      if (state.pageTurnMode === "scroll" || state.epubMode) return;
      if (
        e.target.closest("button") ||
        e.target.closest("input") ||
        e.target.closest("textarea") ||
        e.target.closest("#reader-nav")
      ) {
        return;
      }

      readerZoomState.hasMoved = false;

      if (e.touches.length === 2) {
        readerZoomState.isPinching = true;
        readerZoomState.isPanning = false;
        readerZoomState.hasMoved = true;
        readerZoomState.initialDistance = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        readerZoomState.initialScale = readerZoomState.scale;
        readerZoomState.initialTranslateX = readerZoomState.translateX;
        readerZoomState.initialTranslateY = readerZoomState.translateY;
        readerZoomState.pinchCenterX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
        readerZoomState.pinchCenterY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      } else if (e.touches.length === 1) {
        readerZoomState.touchStartX = e.touches[0].clientX;
        readerZoomState.touchStartY = e.touches[0].clientY;
        readerZoomState.swipeDeltaX = 0;
        readerZoomState.swipeDeltaY = 0;
        readerZoomState.gestureAxis = null;
        readerZoomState.touchStartScrollTop = el.readerContent ? el.readerContent.scrollTop : 0;

        if (readerZoomState.scale > 1.05) {
          readerZoomState.isPanning = true;
          readerZoomState.isPinching = false;
          readerZoomState.lastTouchX = e.touches[0].clientX;
          readerZoomState.lastTouchY = e.touches[0].clientY;
        }
      }
    },
    { passive: true }
  );

  el.readerContent.addEventListener(
    "touchmove",
    (e) => {
      if (state.pageTurnMode === "scroll" || state.epubMode) return;
      if (readerZoomState.isPinching && e.touches.length === 2) {
        if (e.cancelable) e.preventDefault();
        readerZoomState.hasMoved = true;

        const currentDist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        if (readerZoomState.initialDistance > 0) {
          const ratio = currentDist / readerZoomState.initialDistance;
          const targetScale = Math.min(
            Math.max(readerZoomState.initialScale * ratio, 0.9),
            readerZoomState.maxScale + 0.5
          );

          const curCenterX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
          const curCenterY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
          const dCenterX = curCenterX - readerZoomState.pinchCenterX;
          const dCenterY = curCenterY - readerZoomState.pinchCenterY;

          readerZoomState.scale = targetScale;
          readerZoomState.translateX = readerZoomState.initialTranslateX + dCenterX;
          readerZoomState.translateY = readerZoomState.initialTranslateY + dCenterY;
          applyZoomTransform(false);
        }
      } else if (
        readerZoomState.isPanning &&
        e.touches.length === 1 &&
        readerZoomState.scale > 1.05
      ) {
        const dx = e.touches[0].clientX - readerZoomState.lastTouchX;
        const dy = e.touches[0].clientY - readerZoomState.lastTouchY;

        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
          readerZoomState.hasMoved = true;
          if (e.cancelable) e.preventDefault();

          readerZoomState.translateX += dx;
          readerZoomState.translateY += dy;
          clampPanBounds();
          applyZoomTransform(false);

          readerZoomState.lastTouchX = e.touches[0].clientX;
          readerZoomState.lastTouchY = e.touches[0].clientY;
        }
      } else if (e.touches.length === 1 && readerZoomState.scale <= 1.05) {
        const dx = e.touches[0].clientX - readerZoomState.touchStartX;
        const dy = e.touches[0].clientY - readerZoomState.touchStartY;
        readerZoomState.swipeDeltaX = dx;
        readerZoomState.swipeDeltaY = dy;
        if (Math.abs(dx) > 8 || Math.abs(dy) > 8) {
          readerZoomState.hasMoved = true;
          const scrolledVertically = el.readerContent && Math.abs(el.readerContent.scrollTop - readerZoomState.touchStartScrollTop) > 4;
          if (scrolledVertically) {
            readerZoomState.gestureAxis = "vertical";
          } else if (readerZoomState.gestureAxis === null) {
            // Lock the gesture direction on first clear move (matching Mac SwipePager's 1.5x bias).
            readerZoomState.gestureAxis = Math.abs(dx) > Math.abs(dy) * 1.5 ? "horizontal" : "vertical";
          }
          // Only block browser horizontal gesture navigation once clearly locked horizontal.
          if (readerZoomState.gestureAxis === "horizontal" && e.cancelable) {
            e.preventDefault();
          }
        }
      }
    },
    { passive: false }
  );

  const handleTouchEnd = (e) => {
    if (state.pageTurnMode === "scroll" || state.epubMode || e.target.closest("button, input, textarea, #reader-nav")) return;
    if (e.type === "touchcancel") {
      readerZoomState.hasMoved = true;
      readerZoomState.isPinching = false;
      readerZoomState.isPanning = false;
      return;
    }
    if (readerZoomState.isPinching && e.touches.length < 2) {
      readerZoomState.isPinching = false;
      if (readerZoomState.scale < 1.05) {
        resetZoom(true);
      } else {
        readerZoomState.scale = Math.min(readerZoomState.scale, readerZoomState.maxScale);
        clampPanBounds();
        applyZoomTransform(true);
      }
    } else if (readerZoomState.isPanning && e.touches.length === 0) {
      readerZoomState.isPanning = false;
      clampPanBounds();
      applyZoomTransform(true);
    } else if (e.touches.length === 0 && readerZoomState.scale <= 1.05) {
      const endTouch = e.changedTouches && e.changedTouches[0];
      if (endTouch && readerZoomState.touchStartX) {
        readerZoomState.swipeDeltaX = endTouch.clientX - readerZoomState.touchStartX;
        readerZoomState.swipeDeltaY = endTouch.clientY - readerZoomState.touchStartY;
      }
      const canSwipe = state.pageTurnMode === "swipe" || state.pageTurnMode === "both";
      const absX = Math.abs(readerZoomState.swipeDeltaX);
      const absY = Math.abs(readerZoomState.swipeDeltaY);
      const scrolledVertically = el.readerContent && Math.abs(el.readerContent.scrollTop - readerZoomState.touchStartScrollTop) > 8;
      if (canSwipe && !scrolledVertically && readerZoomState.gestureAxis === "horizontal" && absX > 36 && absX > absY * 1.5) {
        readerZoomState.hasMoved = true;
        // Swipe left brings in the page on the right (next, or previous in a right-to-left book)
        stepScreen(readerZoomState.swipeDeltaX < 0 ? 1 : -1);
      }
    }

    // Double-tap to zoom toggle
    if (e.touches.length === 0 && !readerZoomState.hasMoved) {
      const now = Date.now();
      if (now - readerZoomState.lastTapTime < 320) {
        readerZoomState.lastTapTime = 0;
        if (readerZoomState.scale > 1.1) {
          resetZoom(true);
        } else {
          const touch = e.changedTouches && e.changedTouches[0];
          if (touch) {
            zoomTo(2.2, touch.clientX, touch.clientY, true);
          } else {
            zoomTo(2.2, window.innerWidth / 2, window.innerHeight / 2, true);
          }
        }
      } else {
        readerZoomState.lastTapTime = now;
      }
    }

  };

  el.readerContent.addEventListener("touchend", handleTouchEnd, { passive: true });
  el.readerContent.addEventListener("touchcancel", handleTouchEnd, { passive: true });

  // Wheel / Trackpad pinch-to-zoom support
  el.readerContent.addEventListener(
    "wheel",
    (e) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        const delta = -e.deltaY * 0.006;
        const newScale = Math.min(
          Math.max(readerZoomState.scale + delta, readerZoomState.minScale),
          readerZoomState.maxScale
        );
        zoomTo(newScale, e.clientX, e.clientY, false);
      }
    },
    { passive: false }
  );
}

window.addEventListener("resize", () => {
  if (state.currentDoc && readerZoomState.scale > 1.05) {
    resetZoom(false);
  }
});

// --- Converter Modal ---
function updateSliderUI() {
  const val = parseInt(el.qualitySlider.value, 10);
  const profile = CONVERTER_PROFILES[val] || CONVERTER_PROFILES[3];
  el.sliderStopName.textContent = profile.name;
  el.sliderDescription.textContent = profile.desc;
}

el.qualitySlider.addEventListener("input", updateSliderUI);

function openConverterModal(docId = null, docName = null) {
  el.converterProgressArea.style.display = "none";
  el.converterResultArea.style.display = "none";
  el.btnConverterStart.disabled = false;
  el.btnConverterStart.textContent = "Start Optimization";
  el.qualitySlider.value = "3";
  updateSliderUI();

  if (docId) {
    el.converterDocId.value = docId;
    el.converterDocName.value = docName || "Library Document";
  } else {
    el.converterDocId.value = "";
    el.converterDocName.value = "";
  }
  el.converterFileInput.value = "";

  el.converterModal.style.display = "flex";
}

function closeConverterModal() {
  el.converterModal.style.display = "none";
  if (state.converterPollInterval) {
    clearInterval(state.converterPollInterval);
    state.converterPollInterval = null;
  }
}

if (el.btnOpenConverter) {
  el.btnOpenConverter.addEventListener("click", () => {
    if (el.newItemDropdown) el.newItemDropdown.style.display = "none";
    openConverterModal();
  });
}
el.btnConverterClose.addEventListener("click", closeConverterModal);
el.btnConverterCancel.addEventListener("click", closeConverterModal);

el.btnConverterUploadTrigger.addEventListener("click", () => {
  el.converterFileInput.click();
});

el.converterFileInput.addEventListener("change", (e) => {
  const file = e.target.files[0];
  if (file) {
    el.converterDocId.value = "";
    el.converterDocName.value = file.name;
  }
});

el.btnConverterStart.addEventListener("click", async () => {
  const qualityStop = parseInt(el.qualitySlider.value, 10);
  const splitSpreads = el.chkSplitSpreads.checked;
  const mangaMode = el.chkMangaMode.checked;
  const device = el.converterDevice ? el.converterDevice.value : "paper_pro";
  const docId = el.converterDocId.value;
  const uploadedFile = el.converterFileInput.files[0];

  if (!docId && !uploadedFile) {
    showToast("Please select a document or upload a file first.", "warning");
    return;
  }

  el.btnConverterStart.disabled = true;
  el.converterProgressArea.style.display = "block";
  el.converterProgressBar.style.width = "0%";
  el.converterProgressText.textContent = "Starting conversion job...";

  try {
    let jobId = null;

    // Convert existing document
    if (docId) {
      const res = await fetch(`/api/documents/${docId}/convert`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          quality_stop: qualityStop,
          split_spreads: splitSpreads,
          manga_mode: mangaMode,
          device: device,
        }),
      });
      if (!res.ok) {
        const err = await res.json();
        throw new Error(err.detail || "Failed to start conversion");
      }
      const data = await res.json();
      jobId = data.job_id;
    }
    // Convert uploaded file
    else if (uploadedFile) {
      const formData = new FormData();
      formData.append("file", uploadedFile);
      formData.append("quality_stop", qualityStop);
      formData.append("split_spreads", splitSpreads);
      formData.append("manga_mode", mangaMode);
      formData.append("device", device);

      const res = await fetch("/api/converter/upload", {
        method: "POST",
        body: formData,
      });
      if (!res.ok) {
        const err = await res.json();
        throw new Error(err.detail || "Failed to upload file");
      }
      const data = await res.json();
      jobId = data.job_id;
    }

    state.activeConverterJobId = jobId;

    // Poll job status
    state.converterPollInterval = setInterval(async () => {
      try {
        const jRes = await fetch(`/api/converter/jobs/${jobId}`);
        if (!jRes.ok) return;
        const job = await jRes.json();

        if (job.status === "processing") {
          const pct = job.progress_percent || 0;
          el.converterProgressBar.style.width = `${pct}%`;
          el.converterProgressText.textContent = `Processing page ${job.current_page} of ${job.total_pages} (${pct}%)...`;
        } else if (job.status === "done") {
          clearInterval(state.converterPollInterval);
          state.converterPollInterval = null;
          el.converterProgressBar.style.width = "100%";
          el.converterProgressArea.style.display = "none";
          el.converterResultArea.style.display = "block";

          const origMb = (job.original_size / (1024 * 1024)).toFixed(1);
          const resMb = (job.result_size / (1024 * 1024)).toFixed(1);
          const redText =
            job.reduction_percent >= 0
              ? `${job.reduction_percent}% reduction`
              : `+${Math.abs(job.reduction_percent)}% (upscaled)`;
          el.converterResultStats.innerHTML = `
            <strong>Pages:</strong> ${job.total_pages} &nbsp;|&nbsp;
            <strong>Original:</strong> ${origMb} MB &nbsp;➔&nbsp;
            <strong>Optimized:</strong> ${resMb} MB
            (${redText})<br>
            <span style="font-size: 0.82rem; color: var(--text-secondary); margin-top: 0.25rem; display: block;">
              Single-layer linearized PDF formatted for your screen. Loads instantly on reMarkable.
            </span>
          `;
          el.btnConverterDownload.href = `/api/converter/jobs/${jobId}/download`;
          showToast("Document optimization complete!", "success");
        } else if (job.status === "error") {
          clearInterval(state.converterPollInterval);
          state.converterPollInterval = null;
          el.converterProgressArea.style.display = "none";
          showToast(`Conversion error: ${job.error}`, "error");
          el.btnConverterStart.disabled = false;
        }
      } catch (err) {
        console.error("Job poll error", err);
      }
    }, 600);
  } catch (err) {
    el.converterProgressArea.style.display = "none";
    showToast(`Failed to start job: ${err.message}`, "error");
    el.btnConverterStart.disabled = false;
  }
});

// --- Search Implementation ---
let searchDebounce = null;

function triggerSearch() {
  clearTimeout(searchDebounce);
  const q = el.searchInput.value.trim();
  if (el.btnSearchClear) {
    el.btnSearchClear.style.display = q.length > 0 ? "block" : "none";
  }
  if (q.length < 2) {
    el.searchDropdown.style.display = "none";
    return;
  }

  searchDebounce = setTimeout(async () => {
    try {
      const url = new URL("/api/search", window.location.origin);
      url.searchParams.set("q", q);
      url.searchParams.set("limit", "15");
      url.searchParams.set("only_notes", state.searchOnlyNotes ? "true" : "false");
      url.searchParams.set("include_excluded", "false");

      const res = await fetch(url);
      if (!res.ok) return;
      const results = await res.json();
      renderSearchResults(results);
    } catch (err) {
      console.error("Search failed", err);
    }
  }, 250);
}

el.searchInput.addEventListener("input", triggerSearch);

function renderSearchResults(results) {
  if (results.length === 0) {
    el.searchDropdown.innerHTML = `<div style="padding: 1rem; color: var(--text-muted); text-align: center;">No matches found</div>`;
    el.searchDropdown.style.display = "block";
    return;
  }

  el.searchDropdown.innerHTML = "";
  results.forEach((r) => {
    const item = document.createElement("div");
    item.className = "search-item";
    item.innerHTML = `
      <div style="font-weight: 600; font-size: 0.9rem; margin-bottom: 0.2rem; display: flex; justify-content: space-between;">
        <span>${escapeHtml(r.visible_name)}</span>
        <span style="font-size: 0.72rem; color: var(--text-muted);">${r.file_type || r.type}</span>
      </div>
      <div style="font-size: 0.78rem; color: var(--text-secondary); line-height: 1.3;">
        ${r.source === 'tag' ? 'Tag match: ' : ''}
        ${escapeHtml(r.snippet).replaceAll("&lt;mark&gt;", "<mark>").replaceAll("&lt;/mark&gt;", "</mark>")}
      </div>
    `;

    item.addEventListener("click", () => {
      el.searchDropdown.style.display = "none";
      el.searchInput.value = "";
      openReader(r.doc_id, r.page_idx || 0);
    });

    el.searchDropdown.appendChild(item);
  });
  el.searchDropdown.style.display = "block";
}

document.addEventListener("click", (e) => {
  if (!el.searchInput.contains(e.target) && !el.searchDropdown.contains(e.target)) {
    el.searchDropdown.style.display = "none";
  }
});

// Search clear button
if (el.btnSearchClear) {
  el.btnSearchClear.addEventListener("click", () => {
    el.searchInput.value = "";
    el.btnSearchClear.style.display = "none";
    el.searchDropdown.style.display = "none";
    el.searchInput.focus();
  });
}

// --- Keyboard Shortcuts ---
window.addEventListener("keydown", (e) => {
  if (e.key === "/" && !e.target.closest?.("input, textarea, select, [contenteditable]") && el.readerView.style.display !== "flex") {
    e.preventDefault();
    el.searchInput.focus();
    el.searchInput.select();
    return;
  }

  if (state.currentView === "settings") {
    if (e.key === "Escape") {
      navigateToView("library", true);
      return;
    }
  }

  if (el.moveFolderModal?.open || el.newFolderModal?.open) {
    return;
  }
  if (el.authModal.style.display === "flex") {
    if (e.key === "Escape") closeAuthModal();
    return;
  }
  if (el.converterModal.style.display === "flex") {
    if (e.key === "Escape") closeConverterModal();
    return;
  }
  if (el.quickCaptureModal && el.quickCaptureModal.style.display === "flex") {
    if (e.key === "Escape") closeQuickCapture();
    return;
  }
  const highlightsModal = document.getElementById("highlights-modal");
  if (highlightsModal?.style.display === "flex") {
    if (e.key === "Escape") highlightsModal.style.display = "none";
    return;
  }
  if (el.handwritingModal && el.handwritingModal.style.display === "flex") {
    if (e.key === "Escape") closeHandwritingModal();
    return;
  }
  const askModal = document.getElementById("ask-modal");
  if (askModal?.style.display === "flex") {
    if (e.key === "Escape") closeAskModal();
    return;
  }
  const meetingsModal = document.getElementById("meetings-modal");
  if (meetingsModal?.style.display === "flex") {
    if (e.key === "Escape") closeMeetingsModal();
    return;
  }

  if (state.currentView === "library" && el.readerView.style.display !== "flex" && !e.target.closest?.("input, textarea, select, [contenteditable]")) {
    if (e.key === "Escape" && (state.selectionMode || state.selectedDocIds.size > 0)) {
      e.preventDefault();
      exitSelectionMode(true);
      return;
    }
    if ((e.key === "m" || e.key === "M") && state.selectedDocIds.size > 0) {
      e.preventDefault();
      const selected = getSelectedDocs();
      if (selected.length > 0) openMoveFolderModal(selected);
      return;
    }
  }

  if ((e.key === "c" || e.key === "C") && e.target.tagName !== "INPUT" && e.target.tagName !== "TEXTAREA" && el.readerView.style.display !== "flex") {
    e.preventDefault();
    openQuickCapture();
    return;
  }

  if (el.readerView.style.display === "flex") {
    if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") {
      if (e.target === el.readerPageInput && e.key === "Escape") {
        e.preventDefault();
        closePageJumpInput(false);
      }
      return;
    }
    if (e.key === "Escape") {
      if (isSidePanelOpen()) {
        toggleSidePanel(false);
      } else if (state.isFullscreen) {
        toggleFullscreenMode(false);
      } else {
        closeReader();
      }
    } else if (e.key === "g" || e.key === "G") {
      e.preventDefault();
      openPageJumpInput();
    } else if (e.key === "f" || e.key === "F") {
      e.preventDefault();
      toggleFullscreenMode();
    } else if (e.key === "ArrowLeft") {
      stepScreen(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      stepScreen(1);
    } else if (e.key === "k" || e.key === "p") {
      stepPage(-1);
    } else if (e.key === "j" || e.key === "n" || e.key === " ") {
      e.preventDefault();
      stepPage(1);
    } else if (e.key === "b" || e.key === "B") {
      toggleBookmark();
    } else if (e.key === "c" || e.key === "C") {
      toggleSidePanel();
    } else if (e.key === "d") {
      el.btnPageDarkToggle.click();
    } else if (e.key === "2") {
      if (!state.epubMode) toggleTwoPage();
    } else if (state.epubMode && (e.key === "-" || e.key === "_")) {
      e.preventDefault();
      setEpubFontScale(state.epubFontScale - 0.1);
    } else if (state.epubMode && (e.key === "=" || e.key === "+")) {
      e.preventDefault();
      setEpubFontScale(state.epubFontScale + 0.1);
    } else if (state.epubMode && e.key === "[") {
      e.preventDefault();
      stepPage(-1);
    } else if (state.epubMode && e.key === "]") {
      e.preventDefault();
      stepPage(1);
    }
  }
});

function escapeHtml(text) {
  // Quotes too: results are also placed inside attributes like title="..."
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// --- Tasks Controller ---
function isPlainLinkClick(event) {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
}

function followViewLink(event, view) {
  if (!isPlainLinkClick(event)) return;
  event.preventDefault();
  navigateToView(view);
}

function openTasksPage() {
  navigateToView("tasks");
}

el.btnTasksToggle?.addEventListener("click", (event) => followViewLink(event, "tasks"));
el.btnTasksBack?.addEventListener("click", (event) => followViewLink(event, "library"));

// --- Highlights from every book ---
let highlightBooks = null;

async function openHighlightsModal() {
  const modal = document.getElementById("highlights-modal");
  const list = document.getElementById("highlights-list");
  if (!modal || !list) return;
  modal.style.display = "flex";
  document.getElementById("highlights-filter")?.focus();
  if (!highlightBooks) {
    // The first look reads every annotated page, so it can take a while; later ones are cached.
    list.innerHTML = `<p class="side-empty">Gathering highlights from your books…</p>`;
    try {
      const res = await fetch("/api/highlights");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      highlightBooks = (await res.json()).books || [];
    } catch (e) {
      list.innerHTML = `<p class="side-empty">Couldn't load highlights: ${escapeHtml(e.message)}</p>`;
      return;
    }
  }
  renderHighlightsList();
}

function renderHighlightsList() {
  const list = document.getElementById("highlights-list");
  const q = (document.getElementById("highlights-filter")?.value || "").trim().toLowerCase();
  const books = (highlightBooks || [])
    .map((b) => ({ ...b, highlights: b.highlights.filter((h) => !q || h.text.toLowerCase().includes(q) || b.title.toLowerCase().includes(q)) }))
    .filter((b) => b.highlights.length);
  if (!books.length) {
    list.innerHTML = `<p class="side-empty">${q ? "No highlights match." : "No highlights yet. Highlight text in a PDF or EPUB on your tablet and it will show up here after a sync."}</p>`;
    return;
  }
  list.innerHTML = books
    .map(
      (b) => `<section class="highlight-book">
        <h3><button class="highlight-book-title" data-doc-id="${escapeHtml(b.doc_id)}" data-page="">${escapeHtml(b.title)}</button>
          <span class="side-item-page">${b.highlights.length}</span></h3>
        ${b.highlights
          .map((h) => sideItem(h.page, `<span class="side-item-text side-highlight" style="border-color:${escapeHtml(h.color)}">${escapeHtml(h.text)}</span>`).replace("<button ", `<button data-doc-id="${escapeHtml(b.doc_id)}" `))
          .join("")}
      </section>`,
    )
    .join("");
}

document.getElementById("highlights-list")?.addEventListener("click", (e) => {
  const target = e.target.closest("[data-doc-id]");
  if (!target) return;
  document.getElementById("highlights-modal").style.display = "none";
  openReader(target.dataset.docId, target.dataset.page === "" ? null : Number(target.dataset.page));
});
document.getElementById("highlights-filter")?.addEventListener("input", renderHighlightsList);
document.getElementById("btn-highlights-toggle")?.addEventListener("click", openHighlightsModal);
document.getElementById("btn-highlights-close")?.addEventListener("click", () => {
  document.getElementById("highlights-modal").style.display = "none";
  if (typeof updateMacSectionTabActive === "function") {
    updateMacSectionTabActive(state.currentView);
  }
});
document.getElementById("highlights-modal")?.addEventListener("click", (e) => {
  if (e.target.id === "highlights-modal") {
    e.target.style.display = "none";
    if (typeof updateMacSectionTabActive === "function") {
      updateMacSectionTabActive(state.currentView);
    }
  }
});

let tasksSnapshot = null;
let tasksRequest = 0;
let taskEngineEnabled = null;
let loadingTaskEngine = false;
let loadingNotebookSync = false;
const engineToggle = document.getElementById("toggle-task-engine");
const completeAllButton = document.getElementById("btn-tasks-complete-all");
const externalSyncButton = document.getElementById("btn-tasks-sync-external");
const busyTaskButtons = new Set();
const busyTaskIds = new Set();

el.taskFilterPills.forEach((pill) => {
  pill.addEventListener("click", () => {
    state.currentTaskFilter = pill.dataset.taskFilter;
    el.taskFilterPills.forEach((p) => {
      p.classList.toggle("active", p === pill);
      p.setAttribute("aria-pressed", String(p === pill));
    });
    if (tasksSnapshot) renderTasks(true);
    else fetchTasks();
  });
});

function taskListMessage(message, retry = false, hint = "") {
  el.tasksList.innerHTML = `<li class="tasks-empty"><p>${escapeHtml(message)}</p>
    ${hint ? `<p>${escapeHtml(hint)}</p>` : ""}
    ${retry ? '<button type="button" class="btn tasks-retry">Try again</button>' : ""}</li>`;
  document.getElementById("tasks-list-status").textContent = message;
}

async function fetchTasks() {
  const request = ++tasksRequest;
  if (state.currentView === "tasks" && !tasksSnapshot) taskListMessage("Loading tasks…");
  try {
    const res = await fetch("/api/tasks");
    if (!res.ok) throw new Error(res.statusText);
    const snapshot = await res.json();
    if (request !== tasksRequest) return;
    tasksSnapshot = snapshot;
    const openTasks = snapshot.filter((t) => t.status === "open");
    const openCount = openTasks.length;
    if (el.tasksBadge) {
      el.tasksBadge.textContent = openCount;
      el.tasksBadge.style.display = openCount ? "inline-block" : "none";
    }
    if (el.tasksCountPill) el.tasksCountPill.textContent = `${openCount} open`;
    if (completeAllButton) completeAllButton.hidden = openCount === 0;
    const macCount = document.getElementById("mac-tab-tasks-count");
    if (macCount) macCount.textContent = openCount ? String(openCount) : "";
    renderMacTodayColumn(openTasks);
    if (state.currentView === "tasks") renderTasks();
  } catch (err) {
    if (request !== tasksRequest) return;
    tasksSnapshot = null;
    if (state.currentView === "tasks") taskListMessage("Couldn’t load tasks.", true);
    if (completeAllButton) completeAllButton.hidden = true;
    if (el.tasksCountPill) el.tasksCountPill.textContent = "";
  }
}

function renderTasks(filterChanged = false) {
  const filter = state.currentTaskFilter;
  const tasks = tasksSnapshot.filter((t) => filter === "all" || t.status === filter);
  if (!tasks.length) {
    const message = { open: "No open tasks", completed: "No completed tasks", all: "No tasks yet" }[filter];
    const hint = filter === "completed" ? "Tasks you complete appear here." : "Tasks from your notebooks and synced lists appear here.";
    const hadFocus = el.tasksList.contains(document.activeElement);
    taskListMessage(message, false, hint);
    if (hadFocus) document.querySelector("[data-task-filter].active")?.focus();
    return;
  }

  const previousFocus = document.activeElement;
  const previousRow = previousFocus?.closest("#tasks-list .task-item");
  const previousIndex = previousRow ? Array.prototype.indexOf.call(el.tasksList.children, previousRow) : -1;
  const focusClass = previousFocus?.classList.contains("task-checkbox") ? ".task-checkbox" :
    previousFocus?.classList.contains("task-source-link") ? ".task-source-link" : ".task-actions-toggle";

  // Keep a draft and caret intact if a background refresh arrives while typing.
  if (!filterChanged && el.tasksList.querySelector(".task-edit-input")) return;
  const openMenu = el.tasksList.querySelector("details[open]")?.closest(".task-item").dataset.taskId;
  const rows = tasks.map((t) => {
    const completed = t.status === "completed";
    const text = escapeHtml(t.clean_text || t.raw_text || "");
    const provider = t.external_provider;
    const badge = provider ? `<span class="ts-provider-badge ${escapeHtml(provider)}">${escapeHtml(TS_PROVIDER_LABELS[provider] || provider)}${t.external_list_name ? " · " + escapeHtml(t.external_list_name) : ""}</span>` : "";
    const source = t.doc_id ? `<button type="button" class="task-source-link" title="Open source page${t.marker_type ? " · " + escapeHtml(t.marker_type) : ""}">${escapeHtml(t.doc_name || "Document")} · p. ${Number(t.page_idx || 0) + 1}</button>` :
      (badge ? "" : `<span class="task-origin">${t.sync_source === "external" ? "Synced list" : "Quick capture"}</span>`);
    const canPush = !completed && !t.external_id && taskSyncState.config?.handwritten_routing?.enabled;
    const disabled = !taskEngineEnabled || busyTaskIds.has(String(t.id)) ? "disabled" : "";
    return `<li class="task-item${completed ? " task-completed" : ""}" data-task-id="${escapeHtml(t.id)}">
      <label class="task-check-target"><input class="task-checkbox" type="checkbox" ${completed ? "checked" : ""} ${disabled} aria-label="${completed ? "Reopen" : "Complete"} ${text}"></label>
      <div class="task-content"><div class="task-text">${text}</div><div class="task-meta">${source}${badge}</div></div>
      <details class="task-actions" name="task-row-actions" ${openMenu === String(t.id) ? "open" : ""}><summary class="task-actions-toggle" aria-label="Actions for ${text}" title="Task actions"><svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg></summary>
        <div class="task-actions-panel"><button type="button" class="btn-task-edit" ${disabled}>Edit task</button>
          ${canPush ? `<button type="button" class="btn-task-push" ${disabled}>Send to external list</button>` : ""}
          <button type="button" class="btn-task-delete" ${disabled}>Delete task</button></div></details></li>`;
  });
  el.tasksList.innerHTML = rows.join("");
  document.getElementById("tasks-list-status").textContent = `${tasks.length} ${filter === "all" ? "" : filter + " "}task${tasks.length === 1 ? "" : "s"}`;
  if (previousRow) {
    const row = el.tasksList.querySelector(`[data-task-id="${CSS.escape(previousRow.dataset.taskId)}"]`) ||
      el.tasksList.children[Math.min(previousIndex, tasks.length - 1)];
    row.querySelector(focusClass)?.focus({ preventScroll: true });
  }
}

async function taskRequest(url, method, body) {
  const res = await fetch(url, {
    method,
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 409 && url !== "/api/tasks/engine") taskEngineRequest("GET");
    throw new Error(data.detail || res.statusText || `HTTP ${res.status}`);
  }
  return data;
}

function editTask(row, task) {
  const text = row.querySelector(".task-text");
  if (text.querySelector("input")) return;
  const original = text.textContent;
  const input = document.createElement("input");
  input.type = "text";
  input.className = "task-edit-input";
  input.setAttribute("aria-label", "Task text");
  input.value = original;
  text.replaceChildren(input);
  input.focus();
  input.select();
  let saving = false;
  const finish = (value, returnFocus) => {
    saving = true;
    text.textContent = value;
    if (returnFocus && row.isConnected) row.querySelector("summary").focus();
  };
  const save = async (returnFocus) => {
    if (saving) return;
    const next = input.value.trim();
    if (!next || next === original || !taskEngineEnabled) {
      finish(original, returnFocus);
      if (returnFocus && tasksSnapshot) renderTasks();
      return;
    }
    saving = true;
    input.readOnly = true;
    try {
      await taskRequest(`/api/tasks/${encodeURIComponent(task.id)}`, "PATCH", { text: next });
      finish(next, returnFocus && document.activeElement === input);
      await fetchTasks();
    } catch (err) {
      saving = false;
      input.readOnly = false;
      showToast(`Could not save task: ${err.message}`, "error");
    }
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      save(true);
    } else if (event.key === "Escape" && !saving) {
      event.preventDefault();
      finish(original, true);
      if (tasksSnapshot) renderTasks();
    }
  });
  input.addEventListener("blur", () => save(false));
}

el.tasksList?.addEventListener("click", async (event) => {
  if (event.target.closest(".tasks-retry")) {
    await fetchTasks();
    return;
  }
  const row = event.target.closest(".task-item");
  if (!row) return;
  const task = tasksSnapshot?.find((t) => String(t.id) === row.dataset.taskId);
  if (!task) return;
  const button = event.target.closest("button");
  if (!button) return;
  if (button.classList.contains("task-source-link")) {
    openReader(task.doc_id, task.page_idx);
    return;
  }
  if (!taskEngineEnabled || busyTaskIds.has(row.dataset.taskId)) return;
  row.querySelector("details").open = false;
  row.querySelector("summary").focus();
  if (button.classList.contains("btn-task-edit")) {
    editTask(row, task);
    return;
  }
  busyTaskIds.add(row.dataset.taskId);
  row.querySelectorAll("button:not(.task-source-link),input").forEach((control) => { control.disabled = true; });
  try {
    const id = encodeURIComponent(task.id);
    if (button.classList.contains("btn-task-push")) {
      const data = await taskRequest(`/api/task-sync/push/${id}`, "POST");
      showToast(data.pushed ? "Task sent to external list" : "No destination list configured", data.pushed ? "success" : "info");
    } else if (button.classList.contains("btn-task-delete")) {
      const data = await taskRequest(`/api/tasks/${id}`, "DELETE");
      showToast(data.external_deleted ? "Task deleted everywhere" : "Task deleted", "info");
    }
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    busyTaskIds.delete(row.dataset.taskId);
    await fetchTasks();
  }
});

el.tasksList?.addEventListener("change", async (event) => {
  const check = event.target.closest(".task-checkbox");
  if (!check || !taskEngineEnabled) return;
  const id = check.closest(".task-item").dataset.taskId;
  if (busyTaskIds.has(id)) return;
  busyTaskIds.add(id);
  // Keeping the checkbox focused lets the next task receive focus after a filtered row disappears.
  check.setAttribute("aria-busy", "true");
  try {
    await taskRequest(`/api/tasks/${encodeURIComponent(id)}/status`, "POST", { status: check.checked ? "completed" : "open" });
  } catch (err) {
    check.checked = !check.checked;
    showToast(`Could not update task: ${err.message}`, "error");
  } finally {
    busyTaskIds.delete(id);
    await fetchTasks();
  }
});

document.addEventListener("click", (event) => {
  const open = el.tasksList?.querySelector("details[open]");
  if (open && !open.contains(event.target)) open.open = false;
});
el.tasksList?.addEventListener("keydown", (event) => {
  const menu = event.target.closest("details[open]");
  if (event.key === "Escape" && menu) {
    menu.open = false;
    menu.querySelector("summary").focus();
  }
});

function updateTaskControls() {
  [el.taskQuickInput, el.btnTaskQuickAdd, completeAllButton, el.btnTasksScanAll, el.btnSyncTasksNotebook, externalSyncButton]
    .filter(Boolean).forEach((control) => { control.disabled = !taskEngineEnabled || busyTaskButtons.has(control); });
  const note = document.getElementById("task-engine-note");
  if (note) {
    note.hidden = taskEngineEnabled === true || (taskEngineEnabled === null && loadingTaskEngine);
    note.textContent = taskEngineEnabled === null
      ? "Task controls are unavailable. Reopen Tasks to retry."
      : "The task engine is off. Turn it on in Task controls to make changes.";
  }
  for (const button of document.querySelectorAll(".mac-task-check")) {
    button.disabled = !taskEngineEnabled || busyTaskIds.has(button.closest("[data-mac-task-id]").dataset.macTaskId);
  }
  for (const row of el.tasksList?.querySelectorAll(".task-item") || []) {
    row.querySelectorAll(".task-checkbox,.task-actions-panel button").forEach((control) => {
      control.disabled = !taskEngineEnabled || busyTaskIds.has(row.dataset.taskId);
    });
  }
}

async function taskEngineRequest(method, enabled) {
  if (loadingTaskEngine) return;
  loadingTaskEngine = true;
  engineToggle.disabled = true;
  try {
    const data = await taskRequest("/api/tasks/engine", method, method === "PUT" ? { enabled } : undefined);
    taskEngineEnabled = data.engine;
  } catch (err) {
    if (method === "GET") taskEngineEnabled = null;
    showToast(`Task engine setting unavailable: ${err.message}`, "error");
  } finally {
    loadingTaskEngine = false;
    engineToggle.checked = taskEngineEnabled === true;
    engineToggle.disabled = taskEngineEnabled === null;
    updateTaskControls();
  }
}

engineToggle?.addEventListener("change", () => taskEngineRequest("PUT", engineToggle.checked));

const notebookToggle = document.getElementById("toggle-tasks-notebook-sync");
async function setNotebookSync(method, enabled) {
  if (loadingNotebookSync) return;
  loadingNotebookSync = true;
  notebookToggle.disabled = true;
  try {
    const data = await taskRequest("/api/tasks/notebook-sync", method, method === "PUT" ? { enabled } : undefined);
    notebookToggle.checked = data.enabled;
    el.btnSyncTasksNotebook.hidden = !data.enabled;
    if (method === "PUT") showToast(data.enabled ? "Tablet notebook enabled" : "Tablet notebook turned off", "success");
  } catch (err) {
    if (method === "PUT") notebookToggle.checked = !enabled;
    showToast(`Tablet notebook setting unavailable: ${err.message}`, "error");
  } finally {
    loadingNotebookSync = false;
    notebookToggle.disabled = false;
  }
}
notebookToggle?.addEventListener("change", () => setNotebookSync("PUT", notebookToggle.checked));

function loadTasksPage() {
  const engineRequest = taskEngineRequest("GET");
  updateTaskControls();
  return Promise.all([engineRequest, setNotebookSync("GET"), fetchTasks()]);
}

async function runTaskButton(button, label, operation) {
  if (button.disabled || !taskEngineEnabled) return;
  const content = button.innerHTML;
  busyTaskButtons.add(button);
  button.disabled = true;
  button.textContent = label;
  try {
    await operation();
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    busyTaskButtons.delete(button);
    button.innerHTML = content;
    button.disabled = !taskEngineEnabled;
  }
}

completeAllButton?.addEventListener("click", () => {
  const open = tasksSnapshot?.filter((task) => task.status === "open").length || 0;
  if (!open || !confirm(`Mark all ${open} open tasks as completed?`)) return;
  runTaskButton(completeAllButton, "Completing…", async () => {
    const data = await taskRequest("/api/tasks/complete-all", "POST");
    showToast(`${data.completed} tasks marked complete`, "success");
    await fetchTasks();
  });
});

el.btnTasksScanAll?.addEventListener("click", () => {
  runTaskButton(el.btnTasksScanAll, "Scanning…", async () => {
    const data = await taskRequest("/api/tasks/scan-all", "POST");
    showToast(`Scan complete. Found ${data.tasks_found} tasks.`, "success");
    await fetchTasks();
  });
});

// --- Settings View Controller ---
function navigateToView(viewName, updateHistory = true) {
  const changed = state.currentView !== viewName;
  if (changed) ++readerRequest;
  if (state.currentDoc && changed) closeReader(false);
  if (viewName !== "library") exitSelectionMode(false);
  state.currentView = viewName;
  document.documentElement.dataset.view = viewName;
  el.libraryView.style.display = viewName === "library" ? "" : "none";
  el.tasksView.style.display = viewName === "tasks" ? "block" : "none";
  el.settingsView.style.display = viewName === "settings" ? "block" : "none";
  document.title = viewName === "tasks" ? "Tasks · Un-remarkable" : "Un-remarkable";
  updateMacSectionTabActive(viewName);
  if (viewName === "tasks") {
    el.btnTasksToggle.setAttribute("aria-current", "page");
    if (changed) loadTasksPage();
  } else {
    el.btnTasksToggle.removeAttribute("aria-current");
  }
  if (viewName === "settings") {
    loadVisionSettings();
    loadTaskSyncSettings();
    loadDeliverySettings();
    loadSecuritySettings();
    loadDemoModeStatus();
    updateSettingsSystemStats();
    applyAppTheme(state.themePreference);
    applyPageTurnMode(state.pageTurnMode, false);
  } else if (viewName === "library" && changed) {
    renderMacWorkspace();
  }

  if (updateHistory) {
    const url = new URL(location.href);
    url.pathname = viewName === "tasks" ? "/tasks" : "/";
    if (viewName === "settings") url.searchParams.set("view", "settings");
    else url.searchParams.delete("view");
    for (const key of ["read", "page", "doc"]) url.searchParams.delete(key);
    if (url.href !== location.href) history.pushState({view: viewName}, "", url);
    if (changed) {
      window.scrollTo(0, 0);
      if (viewName === "tasks") document.getElementById("tasks-page-title")?.focus({ preventScroll: true });
      if (viewName === "library") el.brandHome.focus({ preventScroll: true });
    }
  }
}

function openSettingsModal() {
  navigateToView("settings", true);
}

function closeSettingsModal() {
  navigateToView("library", true);
}

if (el.btnSettingsToggle) el.btnSettingsToggle.addEventListener("click", () => navigateToView("settings", true));
if (el.btnSettingsBack) el.btnSettingsBack.addEventListener("click", () => navigateToView("library", true));
if (el.btnSettingsClose && el.btnSettingsClose !== el.btnSettingsBack) {
  el.btnSettingsClose.addEventListener("click", () => navigateToView("library", true));
}

if (el.btnToggleKeyVisibility && el.settingsApiKey) {
  el.btnToggleKeyVisibility.addEventListener("click", () => {
    const isPass = el.settingsApiKey.type === "password";
    el.settingsApiKey.type = isPass ? "text" : "password";
    el.btnToggleKeyVisibility.innerHTML = isPass 
      ? '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>' 
      : '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"></path><circle cx="12" cy="12" r="3"></circle></svg>';
  });
}

if (el.btnSettingsSyncTrigger) {
  el.btnSettingsSyncTrigger.addEventListener("click", async () => {
    el.btnSettingsSyncTrigger.disabled = true;
    el.btnSettingsSyncTrigger.textContent = "Triggering...";
    try {
      await fetch("/api/sync/trigger", { method: "POST" });
      showToast("Background sync initiated", "info");
      await fetchStatus();
      await updateSettingsSystemStats();
    } catch (e) {
      showToast(`Sync failed: ${e.message}`, "error");
    } finally {
      el.btnSettingsSyncTrigger.disabled = false;
      el.btnSettingsSyncTrigger.textContent = "Sync Now";
    }
  });
}

if (el.btnSettingsSyncDrawerToggle) {
  el.btnSettingsSyncDrawerToggle.addEventListener("click", () => {
    toggleSyncDrawer();
  });
}

if (el.btnSettingsLogout) {
  el.btnSettingsLogout.addEventListener("click", async () => {
    if (!confirm("Are you sure you want to log out and unlink your reMarkable tablet? Local cached files will remain, but cloud syncing will pause until reconnected.")) {
      return;
    }
    el.btnSettingsLogout.disabled = true;
    el.btnSettingsLogout.textContent = "Unlinking...";
    try {
      const res = await fetch("/api/auth/logout", { method: "POST" });
      if (res.ok) {
        showToast("Tablet successfully unlinked from reMarkable Cloud.", "success");
        await fetchStatus();
        await updateSettingsSystemStats();
      } else {
        showToast("Failed to log out", "error");
      }
    } catch (e) {
      showToast(`Error: ${e.message}`, "error");
    } finally {
      el.btnSettingsLogout.disabled = false;
      el.btnSettingsLogout.textContent = "Log Out / Unlink Tablet";
    }
  });
}

if (el.btnSettingsScanTasks) {
  el.btnSettingsScanTasks.addEventListener("click", async () => {
    el.btnSettingsScanTasks.disabled = true;
    el.btnSettingsScanTasks.textContent = "Scanning documents...";
    try {
      const res = await fetch("/api/tasks/scan-all", { method: "POST" });
      if (res.ok) {
        const data = await res.json();
        showToast(`Scan complete! Extracted ${data.tasks_extracted ?? 0} tasks from ${data.documents_scanned ?? 0} documents.`, "success");
        await updateSettingsSystemStats();
        fetchTasks();
      } else {
        showToast("Scan failed", "error");
      }
    } catch (e) {
      showToast(`Scan failed: ${e.message}`, "error");
    } finally {
      el.btnSettingsScanTasks.disabled = false;
      el.btnSettingsScanTasks.innerHTML = `${ICONS.tasks}<span>Scan Documents for Tasks</span>`;
    }
  });
}

async function updateSettingsSystemStats() {
  const origin = window.location.origin;
  const host = window.location.hostname || "127.0.0.1";

  if (el.mcpHttpUrl) {
    el.mcpHttpUrl.textContent = `${origin}/mcp/sse`;
  }

  const sseSnippet = document.getElementById("mcp-config-sse-snippet");
  if (sseSnippet) {
    sseSnippet.textContent = JSON.stringify({
      mcpServers: {
        remarkable: {
          url: `${origin}/mcp/sse`
        }
      }
    }, null, 2);
  }

  const sshSnippet = document.getElementById("mcp-config-ssh-snippet");
  if (sshSnippet) {
    sshSnippet.textContent = JSON.stringify({
      mcpServers: {
        "remarkable-remote": {
          command: "ssh",
          args: [
            `user@${host}`,
            "docker", "exec", "-i", "rmcompanion", "python", "-m", "rmcompanion.mcp.server"
          ]
        }
      }
    }, null, 2);
  }

  const proxySnippet = document.getElementById("mcp-config-proxy-snippet");
  if (proxySnippet) {
    proxySnippet.textContent = JSON.stringify({
      mcpServers: {
        "remarkable-remote": {
          command: "npx",
          args: [
            "-y",
            "mcp-proxy",
            `${origin}/mcp/sse`
          ]
        }
      }
    }, null, 2);
  }

  // Update cloud sync status
  try {
    const statusRes = await fetch("/api/status");
    if (statusRes.ok) {
      const statusData = await statusRes.json();
      const sync = statusData.sync || {};
      if (el.settingsCloudStatusTitle && el.settingsCloudStatusDesc) {
        if (statusData.demo_mode || sync.demo_mode) {
          el.settingsCloudStatusTitle.textContent = "Connection Status: Demo Mode (Paused)";
          el.settingsCloudStatusDesc.textContent = "Cloud sync is paused while Demo Mode is active. Your real library and reMarkable credentials remain untouched.";
        } else if (!sync.is_authenticated) {
          el.settingsCloudStatusTitle.textContent = "Connection Status: Not Linked";
          el.settingsCloudStatusDesc.textContent = "Your instance is not paired with a reMarkable cloud account. Pair using the link banner or auth code.";
        } else if (sync.status === "syncing") {
          const p = sync.progress || {};
          const pct = p.total_docs > 0 ? Math.round((p.current_doc_idx / p.total_docs) * 100) : 0;
          el.settingsCloudStatusTitle.textContent = `Connection Status: Syncing (${pct}%)`;
          el.settingsCloudStatusDesc.textContent = `Continuous sync active. Stage: ${p.stage || "syncing"}.`;
        } else if (sync.status === "error") {
          el.settingsCloudStatusTitle.textContent = "Connection Status: Sync Error";
          el.settingsCloudStatusDesc.textContent = "Encountered an issue during last sync cycle. Open activity log to inspect details.";
        } else {
          el.settingsCloudStatusTitle.textContent = "Connection Status: Connected & Synced";
          el.settingsCloudStatusDesc.textContent = `Device paired. Last sync generation: ${sync.last_generation || 0}. Real-time cloud sync active.`;
        }
      }
    }
  } catch (e) {
    console.error("Failed to load cloud status in settings", e);
  }

  // Update library diagnostics
  try {
    const [docsRes, tasksRes] = await Promise.all([
      fetch("/api/documents"),
      fetch("/api/tasks")
    ]);
    if (docsRes.ok) {
      const docs = await docsRes.json();
      const realDocs = docs.filter(d => d.type !== "CollectionType");
      const notebooks = realDocs.filter(d => d.file_type === "notebook" || (d.type === "DocumentType" && !d.file_type));
      const pdfsAndEpubs = realDocs.filter(d => d.file_type === "pdf" || d.file_type === "epub");

      if (el.statTotalDocs) el.statTotalDocs.textContent = realDocs.length;
      if (el.statNotebooks) el.statNotebooks.textContent = notebooks.length;
      if (el.statPdfs) el.statPdfs.textContent = pdfsAndEpubs.length;
    }
    if (tasksRes.ok) {
      const tasks = await tasksRes.json();
      if (el.statTasks) el.statTasks.textContent = Array.isArray(tasks) ? tasks.length : "-";
    }
  } catch (e) {
    console.error("Failed to load library diagnostics in settings", e);
  }
}

let modelFetchDebounce = null;

function getEffectiveModel() {
  if (el.settingsModel && el.settingsModel.value === "__custom__") {
    return el.settingsCustomModel ? el.settingsCustomModel.value.trim() : "";
  }
  return el.settingsModel ? el.settingsModel.value.trim() : "gemini-flash-lite-latest";
}

if (el.settingsModel) {
  el.settingsModel.addEventListener("change", () => {
    if (el.settingsCustomModelGroup) {
      const isCustom = el.settingsModel.value === "__custom__";
      el.settingsCustomModelGroup.style.display = isCustom ? "block" : "none";
      if (isCustom && el.settingsCustomModel) {
        el.settingsCustomModel.focus();
      }
    }
  });
}

if (el.btnRefreshModels) {
  el.btnRefreshModels.addEventListener("click", () => {
    fetchAndPopulateVisionModels(getEffectiveModel(), true);
  });
}

async function fetchAndPopulateVisionModels(currentSelected = null, forceRefresh = false) {
  if (!el.settingsModel) return;
  const payload = {
    provider: el.settingsProvider ? el.settingsProvider.value : "gemini",
    api_key: el.settingsApiKey ? el.settingsApiKey.value.trim() : "",
    base_url: el.settingsBaseUrl ? el.settingsBaseUrl.value.trim() : "",
    force_refresh: forceRefresh,
  };

  if (el.btnRefreshModels) {
    el.btnRefreshModels.disabled = true;
    el.btnRefreshModels.textContent = "↻ Pulling...";
  }

  try {
    const res = await fetch("/api/settings/vision/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) return;
    const data = await res.json();
    const models = data.models || [];
    el.settingsModel.innerHTML = "";

    const targetModel = currentSelected || getEffectiveModel() || data.default_model || "gemini-flash-lite-latest";
    let matched = false;

    models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name;
      if (m.id === targetModel || (!targetModel && m.is_recommended)) {
        opt.selected = true;
        matched = true;
      }
      el.settingsModel.appendChild(opt);
    });

    if (targetModel && targetModel !== "__custom__" && !models.some((m) => m.id === targetModel)) {
      const customOpt = document.createElement("option");
      customOpt.value = targetModel;
      customOpt.textContent = `${targetModel} (Current)`;
      customOpt.selected = true;
      matched = true;
      el.settingsModel.insertBefore(customOpt, el.settingsModel.firstChild);
    }

    const enterCustomOpt = document.createElement("option");
    enterCustomOpt.value = "__custom__";
    enterCustomOpt.textContent = "+ Enter custom model name...";
    if (!matched && targetModel) {
      enterCustomOpt.selected = true;
      if (el.settingsCustomModel) el.settingsCustomModel.value = targetModel;
      if (el.settingsCustomModelGroup) el.settingsCustomModelGroup.style.display = "block";
    }
    el.settingsModel.appendChild(enterCustomOpt);

    if (el.settingsModel.value !== "__custom__" && el.settingsCustomModelGroup) {
      el.settingsCustomModelGroup.style.display = "none";
    }

    if (el.settingsModelHint) {
      if (data.live) {
        el.settingsModelHint.textContent = `✓ Pulled live models directly from ${data.provider} API (${models.length} available).`;
        el.settingsModelHint.style.color = "var(--success)";
      } else {
        el.settingsModelHint.textContent = "Standard model options (configure API key to pull live models).";
        el.settingsModelHint.style.color = "var(--text-muted)";
      }
    }
  } catch (e) {
    console.debug("Failed to query vision models", e);
  } finally {
    if (el.btnRefreshModels) {
      el.btnRefreshModels.disabled = false;
      el.btnRefreshModels.textContent = "↻ Pull Live Models";
    }
  }
}

if (el.settingsProvider) {
  el.settingsProvider.addEventListener("change", () => {
    const prov = el.settingsProvider.value;
    const needsBaseUrl = prov === "openai" || prov === "ollama";
    if (el.settingsBaseUrlGroup) {
      el.settingsBaseUrlGroup.style.display = needsBaseUrl ? "block" : "none";
      if (prov === "ollama" && el.settingsBaseUrl && !el.settingsBaseUrl.value.trim()) {
        el.settingsBaseUrl.value = "http://localhost:11434";
      }
    }
    fetchAndPopulateVisionModels(null, true);
  });
}

if (el.settingsApiKey) {
  el.settingsApiKey.addEventListener("input", () => {
    clearTimeout(modelFetchDebounce);
    modelFetchDebounce = setTimeout(() => fetchAndPopulateVisionModels(getEffectiveModel(), true), 600);
  });
}

if (el.settingsBaseUrl) {
  el.settingsBaseUrl.addEventListener("input", () => {
    clearTimeout(modelFetchDebounce);
    modelFetchDebounce = setTimeout(() => fetchAndPopulateVisionModels(getEffectiveModel(), true), 600);
  });
}

function updateHandwritingEngineUi() {
  const engine = el.settingsHandwritingEngine ? el.settingsHandwritingEngine.value : "remarkable";
  if (el.settingsHandwritingLanguageGroup) {
    el.settingsHandwritingLanguageGroup.style.display = engine === "remarkable" ? "block" : "none";
  }
  if (el.settingsHandwritingEngineHint) {
    el.settingsHandwritingEngineHint.textContent =
      engine === "vision"
        ? "Sends rendered notebook pages to the Vision AI provider configured below for search indexing, handwritten * tasks, and reader conversion."
        : "Uses reMarkable's built-in \"Convert to text\" cloud service for search indexing, handwritten * tasks, and reader conversion — no AI API key needed.";
  }
}

if (el.settingsHandwritingEngine) {
  el.settingsHandwritingEngine.addEventListener("change", updateHandwritingEngineUi);
}

async function loadVisionSettings() {
  try {
    const res = await fetch("/api/settings/vision");
    if (!res.ok) return;
    const conf = await res.json();

    if (el.settingsHandwritingEngine) {
      el.settingsHandwritingEngine.value = conf.handwriting_engine || "remarkable";
    }
    if (el.settingsHandwritingLanguage && conf.handwriting_language) {
      el.settingsHandwritingLanguage.value = conf.handwriting_language;
    }
    state.handwritingEngine = conf.handwriting_engine || "remarkable";
    state.handwritingLanguage = conf.handwriting_language || "en_US";
    updateHandwritingEngineUi();

    if (el.settingsProvider) el.settingsProvider.value = conf.provider || "gemini";
    if (el.settingsBaseUrl) el.settingsBaseUrl.value = conf.base_url || "";
    if (el.settingsBaseUrlGroup) {
      const needsBaseUrl = conf.provider === "openai" || conf.provider === "ollama";
      el.settingsBaseUrlGroup.style.display = needsBaseUrl ? "block" : "none";
    }

    await fetchAndPopulateVisionModels(conf.model || "gemini-flash-lite-latest");

    if (el.settingsKeyStatus) {
      if (conf.api_key_set) {
        if (conf.api_key_source === "environment") {
          el.settingsKeyStatus.textContent = `✓ Key active from container environment (${conf.api_key_masked})`;
        } else {
          el.settingsKeyStatus.textContent = `✓ Key saved in database (${conf.api_key_masked})`;
        }
        el.settingsKeyStatus.style.color = "var(--success)";
        if (el.settingsApiKey) {
          el.settingsApiKey.placeholder = "Key is set (enter new key to replace)...";
        }
      } else {
        el.settingsKeyStatus.textContent =
          (conf.handwriting_engine || "remarkable") === "remarkable"
            ? "No Vision AI key (not needed for reMarkable handwriting engine)"
            : "No API key configured (Vision AI handwriting OCR inactive)";
        el.settingsKeyStatus.style.color = "var(--text-muted)";
      }
    }
  } catch (e) {
    console.error("Failed to load vision settings", e);
  }
}

if (el.btnSettingsSave) {
  el.btnSettingsSave.addEventListener("click", async () => {
    const payload = {
      provider: el.settingsProvider ? el.settingsProvider.value : "gemini",
      model: getEffectiveModel() || "gemini-flash-lite-latest",
      api_key: el.settingsApiKey ? el.settingsApiKey.value.trim() : "",
      base_url: el.settingsBaseUrl ? el.settingsBaseUrl.value.trim() : "",
      handwriting_engine: el.settingsHandwritingEngine ? el.settingsHandwritingEngine.value : "remarkable",
      handwriting_language: el.settingsHandwritingLanguage ? el.settingsHandwritingLanguage.value : "en_US",
    };

    try {
      const res = await fetch("/api/settings/vision", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        if (el.settingsApiKey) el.settingsApiKey.value = "";
        await loadVisionSettings();
        showToast("Vision OCR settings saved successfully!", "success");
        if (el.settingsTestResult) {
          el.settingsTestResult.style.display = "block";
          el.settingsTestResult.style.backgroundColor = "rgba(34, 197, 94, 0.15)";
          el.settingsTestResult.style.color = "var(--success)";
          el.settingsTestResult.textContent = "✓ Vision OCR settings saved successfully!";
        }
      } else {
        showToast("Failed to save settings", "error");
      }
    } catch (e) {
      showToast(`Error: ${e.message}`, "error");
    }
  });
}

if (el.btnSettingsTest) {
  el.btnSettingsTest.addEventListener("click", async () => {
    el.btnSettingsTest.disabled = true;
    el.btnSettingsTest.textContent = "Testing...";
    if (el.settingsTestResult) {
      el.settingsTestResult.style.display = "block";
      el.settingsTestResult.style.backgroundColor = "var(--bg-tertiary)";
      el.settingsTestResult.style.color = "var(--text-secondary)";
      el.settingsTestResult.textContent = "Sending test ping to vision provider...";
    }

    const payload = {
      provider: el.settingsProvider ? el.settingsProvider.value : "gemini",
      model: getEffectiveModel() || "gemini-flash-lite-latest",
      api_key: el.settingsApiKey ? el.settingsApiKey.value.trim() : "",
      base_url: el.settingsBaseUrl ? el.settingsBaseUrl.value.trim() : "",
    };

    try {
      const res = await fetch("/api/settings/vision/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (res.ok) {
        el.settingsTestResult.style.backgroundColor = "rgba(34, 197, 94, 0.15)";
        el.settingsTestResult.style.color = "var(--success)";
        el.settingsTestResult.textContent = `✓ Success! Connected in ${data.latency_s}s. Reply: "${data.reply}"`;
      } else {
        el.settingsTestResult.style.backgroundColor = "var(--danger-bg)";
        el.settingsTestResult.style.color = "var(--danger)";
        el.settingsTestResult.textContent = `✕ Connection test failed: ${data.detail || "Error"}`;
      }
    } catch (e) {
      if (el.settingsTestResult) {
        el.settingsTestResult.style.backgroundColor = "var(--danger-bg)";
        el.settingsTestResult.style.color = "var(--danger)";
        el.settingsTestResult.textContent = `✕ Error: ${e.message}`;
      }
    } finally {
      el.btnSettingsTest.disabled = false;
      el.btnSettingsTest.textContent = "Test Connection";
    }
  });
}

// --- News & Puzzles Delivery Controller ---
async function loadDeliverySettings() {
  try {
    const res = await fetch("/api/delivery/settings");
    if (!res.ok) return;
    const settings = await res.json();

    if (el.deliveryNewspaperEnabled) el.deliveryNewspaperEnabled.checked = !!(settings.news_enabled ?? settings.newspaper_enabled);
    if (el.deliveryNewspaperTime) el.deliveryNewspaperTime.value = settings.news_delivery_time || settings.newspaper_time || "06:00";
    if (el.deliveryNewspaperFolder) el.deliveryNewspaperFolder.value = settings.news_folder || settings.newspaper_folder || "Daily News";
    if (el.deliveryIncludeWeather) el.deliveryIncludeWeather.checked = (settings.news_include_weather ?? settings.include_weather) !== false;
    if (el.deliveryWeatherLocation) el.deliveryWeatherLocation.value = settings.news_weather_location || settings.weather_location || "";
    if (el.deliveryIncludeWikipedia) el.deliveryIncludeWikipedia.checked = (settings.news_include_wikipedia ?? settings.include_wikipedia) !== false;
    if (el.deliveryNewspaperArticlesPerFeed) el.deliveryNewspaperArticlesPerFeed.value = String(settings.news_articles_per_feed || 2);
    if (el.deliveryIncludeImages) el.deliveryIncludeImages.checked = settings.news_include_images !== false;
    if (el.deliveryNewspaperFullBody) el.deliveryNewspaperFullBody.checked = settings.news_full_body !== false;
    if (el.deliveryRssFeeds) {
      const feeds = settings.news_rss_feeds || settings.rss_feeds || [];
      el.deliveryRssFeeds.value = feeds.join("\n");
      if (!rssCatalogData || !rssCatalogData.feeds || rssCatalogData.feeds.length === 0) {
        await loadRssCatalog();
      } else {
        renderActiveRssFeeds();
        renderRssCatalog();
      }
    }
    if (el.deliveryNewspaperStatus) {
      const lastNews = settings.last_news_delivery || settings.last_newspaper_delivery;
      if (lastNews) {
        const d = new Date(lastNews);
        el.deliveryNewspaperStatus.textContent = `Last delivered: ${d.toLocaleDateString()} ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
      } else {
        el.deliveryNewspaperStatus.textContent = "Not delivered yet";
      }
    }

    if (el.deliveryPuzzlesEnabled) el.deliveryPuzzlesEnabled.checked = !!settings.puzzles_enabled;
    if (el.deliveryPuzzlesTime) el.deliveryPuzzlesTime.value = settings.puzzles_delivery_time || settings.puzzles_time || "06:00";
    if (el.deliveryPuzzlesFolder) el.deliveryPuzzlesFolder.value = settings.puzzles_folder || "Puzzles";
    if (el.deliveryIncludeQuick) el.deliveryIncludeQuick.checked = (settings.puzzles_guardian_quick ?? settings.include_guardian_quick) !== false;
    if (el.deliveryIncludeCryptic) el.deliveryIncludeCryptic.checked = (settings.puzzles_guardian_cryptic ?? settings.include_guardian_cryptic) !== false;
    if (el.deliveryIncludeSudoku) el.deliveryIncludeSudoku.checked = (settings.puzzles_sudoku ?? settings.include_sudoku) !== false;
    if (el.deliverySudokuDifficulty) el.deliverySudokuDifficulty.value = settings.puzzles_sudoku_difficulty || settings.sudoku_difficulty || "medium";
    if (el.deliveryPuzzlesStatus) {
      const lastPuzzles = settings.last_puzzles_delivery;
      if (lastPuzzles) {
        const d = new Date(lastPuzzles);
        el.deliveryPuzzlesStatus.textContent = `Last delivered: ${d.toLocaleDateString()} ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
      } else {
        el.deliveryPuzzlesStatus.textContent = "Not delivered yet";
      }
    }
  } catch (err) {
    console.error("Failed to load delivery settings", err);
  }
}

async function saveDeliverySettings() {
  if (!el.btnDeliverySave) return;
  const rawFeeds = (el.deliveryRssFeeds ? el.deliveryRssFeeds.value : "")
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);

  const payload = {
    news_enabled: el.deliveryNewspaperEnabled ? el.deliveryNewspaperEnabled.checked : false,
    news_delivery_time: el.deliveryNewspaperTime ? el.deliveryNewspaperTime.value : "06:00",
    news_folder: (el.deliveryNewspaperFolder ? el.deliveryNewspaperFolder.value.trim() : "") || "Daily News",
    news_include_weather: el.deliveryIncludeWeather ? el.deliveryIncludeWeather.checked : true,
    news_weather_location: el.deliveryWeatherLocation ? el.deliveryWeatherLocation.value.trim() : "",
    news_include_wikipedia: el.deliveryIncludeWikipedia ? el.deliveryIncludeWikipedia.checked : true,
    news_articles_per_feed: parseInt(el.deliveryNewspaperArticlesPerFeed ? el.deliveryNewspaperArticlesPerFeed.value : "2", 10) || 2,
    news_include_images: el.deliveryIncludeImages?.checked ?? true,
    news_full_body: el.deliveryNewspaperFullBody ? el.deliveryNewspaperFullBody.checked : true,
    news_rss_feeds: rawFeeds,

    puzzles_enabled: el.deliveryPuzzlesEnabled ? el.deliveryPuzzlesEnabled.checked : false,
    puzzles_delivery_time: el.deliveryPuzzlesTime ? el.deliveryPuzzlesTime.value : "06:00",
    puzzles_folder: (el.deliveryPuzzlesFolder ? el.deliveryPuzzlesFolder.value.trim() : "") || "Puzzles",
    puzzles_guardian_quick: el.deliveryIncludeQuick ? el.deliveryIncludeQuick.checked : true,
    puzzles_guardian_cryptic: el.deliveryIncludeCryptic ? el.deliveryIncludeCryptic.checked : true,
    puzzles_sudoku: el.deliveryIncludeSudoku ? el.deliveryIncludeSudoku.checked : true,
    puzzles_sudoku_difficulty: el.deliverySudokuDifficulty ? el.deliverySudokuDifficulty.value : "medium",
  };

  try {
    el.btnDeliverySave.disabled = true;
    if (el.deliverySaveStatus) {
      el.deliverySaveStatus.textContent = "Saving settings...";
      el.deliverySaveStatus.style.color = "var(--text-muted)";
    }

    const res = await fetch("/api/delivery/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Failed to save settings");
    }

    if (el.deliverySaveStatus) {
      el.deliverySaveStatus.textContent = "✓ Settings saved successfully";
      el.deliverySaveStatus.style.color = "var(--success)";
      setTimeout(() => {
        if (el.deliverySaveStatus) el.deliverySaveStatus.textContent = "";
      }, 3500);
    }
    showToast("Delivery settings saved", "success");
  } catch (err) {
    console.error("Save delivery settings error:", err);
    if (el.deliverySaveStatus) {
      el.deliverySaveStatus.textContent = `✗ ${err.message}`;
      el.deliverySaveStatus.style.color = "var(--danger)";
    }
    showToast(err.message, "error");
  } finally {
    if (el.btnDeliverySave) el.btnDeliverySave.disabled = false;
  }
}

async function triggerNewspaperDelivery() {
  if (!el.btnDeliveryNewspaperNow) return;
  const originalText = el.btnDeliveryNewspaperNow.innerHTML;
  try {
    el.btnDeliveryNewspaperNow.disabled = true;
    el.btnDeliveryNewspaperNow.innerHTML = `
      <svg class="spinning" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="2" x2="12" y2="6"></line><line x1="12" y1="18" x2="12" y2="22"></line><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"></line><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"></line><line x1="2" y1="12" x2="6" y2="12"></line><line x1="18" y1="12" x2="22" y2="12"></line><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"></line><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"></line></svg>
      <span>Generating Newspaper...</span>
    `;
    showToast("Generating today's newspaper digest...", "info");

    const res = await fetch("/api/delivery/newspaper/trigger", { method: "POST" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Newspaper delivery failed");
    }
    const data = await res.json();
    showToast(`Delivered newspaper to "${data.folder || 'Daily News'}"!`, "success");
    await loadDeliverySettings();
    await fetchDocuments();
  } catch (err) {
    console.error("Newspaper delivery failed:", err);
    showToast(err.message, "error");
  } finally {
    el.btnDeliveryNewspaperNow.disabled = false;
    el.btnDeliveryNewspaperNow.innerHTML = originalText;
  }
}

async function triggerPuzzlesDelivery() {
  if (!el.btnDeliveryPuzzlesNow) return;
  const originalText = el.btnDeliveryPuzzlesNow.innerHTML;
  try {
    el.btnDeliveryPuzzlesNow.disabled = true;
    el.btnDeliveryPuzzlesNow.innerHTML = `
      <svg class="spinning" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="2" x2="12" y2="6"></line><line x1="12" y1="18" x2="12" y2="22"></line><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"></line><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"></line><line x1="2" y1="12" x2="6" y2="12"></line><line x1="18" y1="12" x2="22" y2="12"></line><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"></line><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"></line></svg>
      <span>Fetching Puzzles...</span>
    `;
    showToast("Fetching Guardian crosswords and generating Sudoku...", "info");

    const res = await fetch("/api/delivery/puzzles/trigger", { method: "POST" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Puzzles delivery failed");
    }
    const data = await res.json();
    const deliveredList = Array.isArray(data.delivered_files)
      ? data.delivered_files
      : (Array.isArray(data.delivered) ? data.delivered : []);
    const count = deliveredList.length;
    showToast(`Delivered ${count} puzzle(s) to "${data.folder || 'Puzzles'}"!`, "success");
    await loadDeliverySettings();
    await fetchDocuments();
  } catch (err) {
    console.error("Puzzles delivery failed:", err);
    showToast(err.message, "error");
  } finally {
    el.btnDeliveryPuzzlesNow.disabled = false;
    el.btnDeliveryPuzzlesNow.innerHTML = originalText;
  }
}

if (el.btnDeliverySave) el.btnDeliverySave.addEventListener("click", saveDeliverySettings);
if (el.btnDeliveryNewspaperNow) el.btnDeliveryNewspaperNow.addEventListener("click", triggerNewspaperDelivery);
if (el.btnDeliveryPuzzlesNow) el.btnDeliveryPuzzlesNow.addEventListener("click", triggerPuzzlesDelivery);

// --- RSS Feed Directory & Discovery Controller ---
let rssCatalogData = { categories: [], presets: [], feeds: [] };
let currentRssCategory = "All";
let pendingPreviewFeed = null;

function getActiveRssFeeds() {
  if (!el.deliveryRssFeeds) return [];
  return el.deliveryRssFeeds.value
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
}

function setActiveRssFeeds(feedUrls) {
  const uniqueUrls = [];
  const seen = new Set();
  for (const u of feedUrls) {
    const trimmed = u.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      uniqueUrls.push(trimmed);
    }
  }
  if (el.deliveryRssFeeds) {
    el.deliveryRssFeeds.value = uniqueUrls.join("\n");
  }
  renderActiveRssFeeds();
  renderRssCatalog();
}

function addRssFeed(url, name = "") {
  const trimmed = (url || "").trim();
  if (!trimmed) return;
  const current = getActiveRssFeeds();
  if (current.includes(trimmed)) {
    showToast(`Feed already in your newspaper: ${name || trimmed}`, "info");
    return;
  }
  current.push(trimmed);
  setActiveRssFeeds(current);
  showToast(`Added feed: ${name || trimmed}`, "success");
}

function removeRssFeed(url) {
  const trimmed = (url || "").trim();
  const current = getActiveRssFeeds();
  const filtered = current.filter((u) => u !== trimmed);
  setActiveRssFeeds(filtered);
  showToast("Removed feed", "info");
}

function renderActiveRssFeeds() {
  if (!el.rssActiveList) return;
  const current = getActiveRssFeeds();
  if (el.rssActiveCount) {
    el.rssActiveCount.textContent = `${current.length} feed${current.length === 1 ? "" : "s"}`;
  }

  if (current.length === 0) {
    el.rssActiveList.innerHTML = `
      <div style="font-size: 0.8rem; color: var(--text-muted); font-style: italic; padding: 0.5rem 0;">
        No feeds selected. Pick from popular feeds below or search/enter a website URL.
      </div>
    `;
    return;
  }

  const feedsList = rssCatalogData.feeds || [];
  el.rssActiveList.innerHTML = current
    .map((feedUrl) => {
      const match = feedsList.find((f) => f.url === feedUrl);
      let displayName = match ? match.name : "";
      if (!displayName) {
        try {
          const u = new URL(feedUrl);
          displayName = u.hostname.replace(/^www\./, "");
        } catch (_) {
          displayName = feedUrl;
        }
      }
      const categoryBadge = match ? `<span class="rss-card-category" style="margin-left: 0.4rem;">${escapeHtml(match.category)}</span>` : "";

      return `
        <div class="rss-active-item" data-url="${escapeHtml(feedUrl)}">
          <div class="rss-active-info">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="color: var(--accent); flex-shrink: 0;"><path d="M4 11a9 9 0 0 1 9 9"></path><path d="M4 4a16 16 0 0 1 16 16"></path><circle cx="5" cy="19" r="1"></circle></svg>
            <div style="min-width: 0; display: flex; align-items: baseline; gap: 0.35rem; flex: 1;">
              <span class="rss-active-title" title="${escapeHtml(displayName)}">${escapeHtml(displayName)}</span>
              ${categoryBadge}
              <span class="rss-active-url" title="${escapeHtml(feedUrl)}">${escapeHtml(feedUrl)}</span>
            </div>
          </div>
          <div class="rss-active-actions">
            <button type="button" class="btn btn-xs btn-rss-preview-item" data-url="${escapeHtml(feedUrl)}" title="Preview recent headlines">
              Preview
            </button>
            <button type="button" class="btn btn-xs btn-rss-remove-item" data-url="${escapeHtml(feedUrl)}" title="Remove feed" style="color: var(--danger); padding: 0 0.35rem;">
              ✕
            </button>
          </div>
        </div>
      `;
    })
    .join("");

  el.rssActiveList.querySelectorAll(".btn-rss-remove-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.getAttribute("data-url");
      removeRssFeed(url);
    });
  });

  el.rssActiveList.querySelectorAll(".btn-rss-preview-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.getAttribute("data-url");
      openRssPreview(url);
    });
  });
}

function renderRssCategoryPills() {
  if (!el.rssCategoryPills) return;
  const categories = rssCatalogData.categories || ["All", "News", "Tech", "Science", "Business", "Culture", "Sports"];
  el.rssCategoryPills.innerHTML = categories
    .map(
      (cat) => `
        <button type="button" class="rss-pill ${cat === currentRssCategory ? "active" : ""}" data-category="${escapeHtml(cat)}">
          ${escapeHtml(cat)}
        </button>
      `
    )
    .join("");

  el.rssCategoryPills.querySelectorAll(".rss-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      currentRssCategory = pill.getAttribute("data-category") || "All";
      renderRssCategoryPills();
      renderRssCatalog();
    });
  });
}

function renderRssCatalog(extraDiscovered = []) {
  if (!el.rssCatalogGrid) return;
  const activeUrls = new Set(getActiveRssFeeds());
  const query = (el.rssSearchInput ? el.rssSearchInput.value.trim().toLowerCase() : "");

  let displayFeeds = [];

  if (extraDiscovered && extraDiscovered.length > 0) {
    displayFeeds.push(...extraDiscovered.map((d) => ({
      name: d.title || "Discovered Feed",
      url: d.url,
      category: "Discovered",
      description: d.description || `Discovered from website (${d.source || 'Auto-detected'})`,
      site_url: d.url,
    })));
  }

  let filtered = rssCatalogData.feeds || [];
  if (currentRssCategory !== "All") {
    filtered = filtered.filter((f) => f.category && f.category.toLowerCase() === currentRssCategory.toLowerCase());
  }
  if (query) {
    filtered = filtered.filter(
      (f) =>
        (f.name && f.name.toLowerCase().includes(query)) ||
        (f.description && f.description.toLowerCase().includes(query)) ||
        (f.category && f.category.toLowerCase().includes(query)) ||
        (f.url && f.url.toLowerCase().includes(query))
    );
  }

  displayFeeds.push(...filtered);

  if (displayFeeds.length === 0) {
    el.rssCatalogGrid.innerHTML = `
      <div style="grid-column: 1 / -1; padding: 1.5rem; text-align: center; color: var(--text-muted); font-size: 0.85rem;">
        No feeds match your search. Enter a website URL above (e.g. <code>nytimes.com</code>) to discover its live RSS feed.
      </div>
    `;
    return;
  }

  el.rssCatalogGrid.innerHTML = displayFeeds
    .map((feed) => {
      const isAdded = activeUrls.has(feed.url);
      const category = feed.category || "General";
      return `
        <div class="rss-card" data-url="${escapeHtml(feed.url)}">
          <div class="rss-card-top">
            <span class="rss-card-title">${escapeHtml(feed.name)}</span>
            <span class="rss-card-category">${escapeHtml(category)}</span>
          </div>
          <div class="rss-card-desc" title="${escapeHtml(feed.description || '')}">${escapeHtml(feed.description || "")}</div>
          <div class="rss-card-url" title="${escapeHtml(feed.url)}">${escapeHtml(feed.url)}</div>
          <div class="rss-card-actions">
            <button type="button" class="btn btn-xs btn-rss-card-preview" data-url="${escapeHtml(feed.url)}" title="Preview headlines">
              Preview
            </button>
            ${
              isAdded
                ? `
                <button type="button" class="btn btn-xs btn-rss-card-toggle" data-url="${escapeHtml(feed.url)}" style="background: var(--bg-tertiary); color: var(--success); font-weight: 600;">
                  ✓ Added
                </button>
              `
                : `
                <button type="button" class="btn btn-xs btn-primary btn-rss-card-toggle" data-url="${escapeHtml(feed.url)}" data-name="${escapeHtml(feed.name)}">
                  + Add
                </button>
              `
            }
          </div>
        </div>
      `;
    })
    .join("");

  el.rssCatalogGrid.querySelectorAll(".btn-rss-card-toggle").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.getAttribute("data-url");
      const name = btn.getAttribute("data-name") || "";
      if (activeUrls.has(url)) {
        removeRssFeed(url);
      } else {
        addRssFeed(url, name);
      }
    });
  });

  el.rssCatalogGrid.querySelectorAll(".btn-rss-card-preview").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.getAttribute("data-url");
      openRssPreview(url);
    });
  });
}

async function openRssPreview(feedUrl) {
  if (!el.rssPreviewModal) return;
  pendingPreviewFeed = feedUrl;
  if (el.rssPreviewFeedTitle) el.rssPreviewFeedTitle.textContent = "Loading Feed Preview...";
  if (el.rssPreviewFeedDesc) el.rssPreviewFeedDesc.textContent = "Fetching channel info and latest articles...";
  if (el.rssPreviewFeedUrl) el.rssPreviewFeedUrl.textContent = feedUrl;
  if (el.rssPreviewArticlesList) {
    el.rssPreviewArticlesList.innerHTML = `
      <div style="display: flex; align-items: center; gap: 0.5rem; color: var(--text-muted); font-size: 0.85rem; padding: 1rem 0;">
        <svg class="spinning" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="2" x2="12" y2="6"></line><line x1="12" y1="18" x2="12" y2="22"></line><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"></line><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"></line><line x1="2" y1="12" x2="6" y2="12"></line><line x1="18" y1="12" x2="22" y2="12"></line><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"></line><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"></line></svg>
        <span>Validating feed and retrieving headlines...</span>
      </div>
    `;
  }

  const activeUrls = new Set(getActiveRssFeeds());
  if (el.btnRssPreviewAdd) {
    if (activeUrls.has(feedUrl)) {
      el.btnRssPreviewAdd.textContent = "✓ In Newspaper (Remove)";
      el.btnRssPreviewAdd.className = "btn";
    } else {
      el.btnRssPreviewAdd.textContent = "+ Add to Newspaper";
      el.btnRssPreviewAdd.className = "btn btn-primary";
    }
  }

  el.rssPreviewModal.style.display = "flex";

  try {
    const res = await fetch("/api/delivery/rss/validate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: feedUrl }),
    });
    if (!res.ok) throw new Error(`Validation HTTP ${res.status}`);
    const data = await res.json();
    const result = data.result || {};

    if (!result.valid) {
      if (el.rssPreviewFeedTitle) el.rssPreviewFeedTitle.textContent = "Feed Error";
      if (el.rssPreviewFeedDesc) el.rssPreviewFeedDesc.textContent = `Could not load RSS feed: ${result.error || "Invalid XML or unreachable host"}`;
      if (el.rssPreviewArticlesList) el.rssPreviewArticlesList.innerHTML = "";
      return;
    }

    if (el.rssPreviewFeedTitle) el.rssPreviewFeedTitle.textContent = result.title || "RSS Feed Preview";
    if (el.rssPreviewFeedDesc) el.rssPreviewFeedDesc.textContent = result.description || "Active RSS / Atom Feed";
    if (el.rssPreviewFeedUrl) el.rssPreviewFeedUrl.textContent = result.url || feedUrl;

    if (el.rssPreviewArticlesList) {
      const articles = result.articles || [];
      if (articles.length === 0) {
        el.rssPreviewArticlesList.innerHTML = `<div style="font-size: 0.85rem; color: var(--text-muted); font-style: italic;">No articles found in feed channel.</div>`;
      } else {
        el.rssPreviewArticlesList.innerHTML = articles
          .map(
            (art, idx) => `
            <div class="rss-preview-item">
              <div style="display: flex; align-items: baseline; gap: 0.4rem;">
                <span style="font-size: 0.75rem; color: var(--accent); font-weight: 600;">${idx + 1}.</span>
                <span class="rss-preview-title">${escapeHtml(art.title)}</span>
              </div>
            </div>
          `
          )
          .join("");
      }
    }
  } catch (err) {
    console.error("RSS validation error:", err);
    if (el.rssPreviewFeedTitle) el.rssPreviewFeedTitle.textContent = "Error Loading Feed";
    if (el.rssPreviewFeedDesc) el.rssPreviewFeedDesc.textContent = err.message || "Failed to contact feed URL";
    if (el.rssPreviewArticlesList) el.rssPreviewArticlesList.innerHTML = "";
  }
}

function closeRssPreview() {
  if (el.rssPreviewModal) el.rssPreviewModal.style.display = "none";
  pendingPreviewFeed = null;
}

async function performRssSearchOrDiscover() {
  if (!el.rssSearchInput) return;
  const q = el.rssSearchInput.value.trim();
  if (!q) {
    if (el.rssSearchStatus) el.rssSearchStatus.textContent = "";
    renderRssCatalog();
    return;
  }

  const isUrlLike = !q.includes(" ") && (q.startsWith("http://") || q.startsWith("https://") || (q.includes(".") && !q.endsWith(".")));

  if (isUrlLike) {
    if (el.rssSearchStatus) {
      el.rssSearchStatus.textContent = "Discovering feed from website...";
      el.rssSearchStatus.style.color = "var(--accent)";
    }
    if (el.btnRssSearch) el.btnRssSearch.disabled = true;

    try {
      const res = await fetch("/api/delivery/rss/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: q }),
      });
      if (!res.ok) throw new Error(`Discovery HTTP ${res.status}`);
      const data = await res.json();
      const discovered = data.discovered || [];

      if (discovered.length === 0) {
        if (el.rssSearchStatus) {
          el.rssSearchStatus.textContent = "No RSS feeds found on website.";
          el.rssSearchStatus.style.color = "var(--text-muted)";
        }
        renderRssCatalog();
      } else {
        if (el.rssSearchStatus) {
          el.rssSearchStatus.textContent = `Found ${discovered.length} feed(s) from website!`;
          el.rssSearchStatus.style.color = "var(--success)";
        }
        renderRssCatalog(discovered);
      }
    } catch (err) {
      console.error("Discovery error:", err);
      if (el.rssSearchStatus) {
        el.rssSearchStatus.textContent = "Failed to discover feeds from site.";
        el.rssSearchStatus.style.color = "var(--danger)";
      }
      renderRssCatalog();
    } finally {
      if (el.btnRssSearch) el.btnRssSearch.disabled = false;
    }
  } else {
    if (el.rssSearchStatus) el.rssSearchStatus.textContent = "";
    renderRssCatalog();
  }
}

async function loadRssCatalog() {
  try {
    const res = await fetch("/api/delivery/rss/catalog");
    if (!res.ok) return;
    rssCatalogData = await res.json();

    if (el.rssPresetPicker && rssCatalogData.presets) {
      el.rssPresetPicker.innerHTML = `
        <option value="">★ Curated Feed Presets...</option>
        ${rssCatalogData.presets.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
      `;
    }

    renderRssCategoryPills();
    renderRssCatalog();
    renderActiveRssFeeds();
  } catch (err) {
    console.error("Failed to load RSS catalog:", err);
  }
}

// Attach RSS Feed Manager Event Listeners
if (el.rssPresetPicker) {
  el.rssPresetPicker.addEventListener("change", (e) => {
    const presetId = e.target.value;
    if (!presetId) return;
    const preset = (rssCatalogData.presets || []).find((p) => p.id === presetId);
    if (preset && preset.feeds) {
      setActiveRssFeeds(preset.feeds);
      showToast(`Loaded "${preset.name}" preset!`, "success");
    }
    e.target.value = "";
  });
}

if (el.btnRssResetDefaults) {
  el.btnRssResetDefaults.addEventListener("click", () => {
    const balanced = (rssCatalogData.presets || []).find((p) => p.id === "balanced");
    const defaultFeeds = (balanced && balanced.feeds) ? balanced.feeds : [
      "https://feeds.bbci.co.uk/news/rss.xml",
      "https://www.theguardian.com/world/rss",
      "https://feeds.npr.org/1001/rss.xml",
      "https://news.ycombinator.com/rss",
      "https://www.theverge.com/rss/index.xml",
      "https://feeds.arstechnica.com/arstechnica/index",
      "https://www.nature.com/nature.rss"
    ];
    setActiveRssFeeds(defaultFeeds);
    showToast("Reset to default daily feeds", "info");
  });
}

if (el.btnToggleRawRss) {
  el.btnToggleRawRss.addEventListener("click", () => {
    if (!el.rssRawContainer) return;
    const isHidden = el.rssRawContainer.style.display === "none";
    el.rssRawContainer.style.display = isHidden ? "block" : "none";
    el.btnToggleRawRss.textContent = isHidden ? "Hide Text" : "Edit as Text";
  });
}

if (el.deliveryRssFeeds) {
  el.deliveryRssFeeds.addEventListener("input", () => {
    renderActiveRssFeeds();
    renderRssCatalog();
  });
}

if (el.btnRssSearch) {
  el.btnRssSearch.addEventListener("click", performRssSearchOrDiscover);
}

if (el.rssSearchInput) {
  el.rssSearchInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      performRssSearchOrDiscover();
    }
  });
  el.rssSearchInput.addEventListener("input", () => {
    const val = el.rssSearchInput.value.trim();
    if (!val.includes(".") && !val.startsWith("http")) {
      renderRssCatalog();
    }
  });
}

if (el.btnRssPreviewClose) el.btnRssPreviewClose.addEventListener("click", closeRssPreview);
if (el.btnRssPreviewDismiss) el.btnRssPreviewDismiss.addEventListener("click", closeRssPreview);
if (el.btnRssPreviewAdd) {
  el.btnRssPreviewAdd.addEventListener("click", () => {
    if (!pendingPreviewFeed) return;
    const activeUrls = new Set(getActiveRssFeeds());
    if (activeUrls.has(pendingPreviewFeed)) {
      removeRssFeed(pendingPreviewFeed);
    } else {
      addRssFeed(pendingPreviewFeed);
    }
    closeRssPreview();
  });
}

// --- Phase 4: Typed Notebook Editor & Markdown Import ---
async function loadTypingPaneText() {
  if (!state.currentDoc) return;
  const pageIdx = state.currentPageIdx || 0;
  if (!el.typingPaneTextarea) return;

  try {
    const res = await fetch(`/api/documents/${state.currentDoc.id}/pages/${pageIdx}/text`);
    if (res.ok) {
      const data = await res.json();
      el.typingPaneTextarea.value = data.text || "";
    } else {
      el.typingPaneTextarea.value = "";
    }
  } catch (e) {
    console.error("Failed to fetch page text", e);
  }
}

if (el.btnReaderTypeToggle) {
  el.btnReaderTypeToggle.addEventListener("click", () => {
    if (!el.readerTypingPane) return;
    const isVisible = el.readerTypingPane.style.display !== "none";
    if (isVisible) {
      el.readerTypingPane.style.display = "none";
      el.btnReaderTypeToggle.classList.remove("active");
      el.btnReaderTypeToggle.textContent = "⌨ Type";
    } else {
      el.readerTypingPane.style.display = "flex";
      el.btnReaderTypeToggle.classList.add("active");
      el.btnReaderTypeToggle.textContent = "✕ Close";
      loadTypingPaneText();
      if (el.typingPaneTextarea) el.typingPaneTextarea.focus();
    }
  });
}

if (el.btnTypingDiscard) {
  el.btnTypingDiscard.addEventListener("click", () => {
    if (el.readerTypingPane) el.readerTypingPane.style.display = "none";
    if (el.btnReaderTypeToggle) {
      el.btnReaderTypeToggle.classList.remove("active");
      el.btnReaderTypeToggle.textContent = "⌨ Type";
    }
  });
}

if (el.btnTypingSave) {
  el.btnTypingSave.addEventListener("click", async () => {
    if (!state.currentDoc || !el.typingPaneTextarea) return;
    const pageIdx = state.currentPageIdx || 0;
    const newText = el.typingPaneTextarea.value;

    el.btnTypingSave.disabled = true;
    el.btnTypingSave.textContent = "Saving...";

    try {
      const res = await fetch(`/api/documents/${state.currentDoc.id}/pages/${pageIdx}/text`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: newText }),
      });
      if (res.ok) {
        // Refresh page SVG render (drop the cached old render first)
        pageSvgCache.delete(`${state.currentDoc.id}_${pageIdx}_true`);
        pageSvgCache.delete(`${state.currentDoc.id}_${pageIdx}_false`);
        await loadCurrentPage();
        fetchTasks();
        showToast("Typed text saved and synced", "success");
        if (el.readerTypingPane) el.readerTypingPane.style.display = "none";
        if (el.btnReaderTypeToggle) {
          el.btnReaderTypeToggle.classList.remove("active");
          el.btnReaderTypeToggle.textContent = "⌨ Type";
        }
      } else {
        showToast("Failed to save typed text", "error");
      }
    } catch (e) {
      showToast(`Error saving text: ${e.message}`, "error");
    } finally {
      el.btnTypingSave.disabled = false;
      el.btnTypingSave.textContent = "Save & Apply";
    }
  });
}

// New Notebook Modal
async function openNewNotebookModal() {
  if (!el.newNotebookModal) return;
  if (el.newNotebookTitle) el.newNotebookTitle.value = "";
  if (el.newNotebookContent) el.newNotebookContent.value = "";

  // Populate folder selector from live /api/folders and preselect current folder
  if (el.newNotebookParent) {
    el.newNotebookParent.innerHTML = '<option value="">(Root Library)</option>';
    try {
      const res = await fetch("/api/folders");
      if (res.ok) {
        const folders = await res.json();
        for (const f of folders) {
          const opt = document.createElement("option");
          opt.value = f.id;
          const prefix = f.depth > 0 ? "— ".repeat(f.depth) : "";
          opt.textContent = `${prefix}${f.visible_name || f.name || "Untitled Folder"}`;
          if (f.id === state.currentFolder) {
            opt.selected = true;
          }
          el.newNotebookParent.appendChild(opt);
        }
      }
    } catch (err) {
      console.debug("Failed to load folders for New Note modal", err);
    }
  }

  el.newNotebookModal.style.display = "flex";
  if (el.newNotebookTitle) el.newNotebookTitle.focus();
}

function closeNewNotebookModal() {
  if (el.newNotebookModal) el.newNotebookModal.style.display = "none";
}

if (el.btnNewNotebook) {
  el.btnNewNotebook.addEventListener("click", openNewNotebookModal);
}
if (el.btnNewNotebookClose) {
  el.btnNewNotebookClose.addEventListener("click", closeNewNotebookModal);
}
if (el.btnNewNotebookCancel) {
  el.btnNewNotebookCancel.addEventListener("click", closeNewNotebookModal);
}

// Import .md file into new notebook
if (el.btnImportFileTrigger && el.mdFileInput) {
  el.btnImportFileTrigger.addEventListener("click", () => el.mdFileInput.click());
  el.mdFileInput.addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (evt) => {
      if (el.newNotebookContent) el.newNotebookContent.value = evt.target.result;
      if (el.newNotebookTitle && !el.newNotebookTitle.value.trim()) {
        el.newNotebookTitle.value = file.name.replace(/\.[^/.]+$/, "");
      }
    };
    reader.readAsText(file);
  });
}

// --- Reader Handwriting Conversion Modal ---
let handwritingScope = "page";
let handwritingRequestSeq = 0;

function updateHandwritingActionButtons() {
  const hasText = Boolean(el.handwritingResultText && el.handwritingResultText.value.trim());
  const busy = Boolean(el.btnHwScopePage && el.btnHwScopePage.disabled);
  if (el.btnHandwritingCopy) el.btnHandwritingCopy.disabled = !hasText || busy;
  if (el.btnHandwritingSave) el.btnHandwritingSave.disabled = !hasText || busy;
}

function setHandwritingScope(scope) {
  handwritingScope = scope === "all" ? "all" : "page";
  if (el.btnHwScopePage) {
    el.btnHwScopePage.classList.toggle("active", handwritingScope === "page");
    el.btnHwScopePage.setAttribute("aria-pressed", handwritingScope === "page" ? "true" : "false");
  }
  if (el.btnHwScopeAll) {
    el.btnHwScopeAll.classList.toggle("active", handwritingScope === "all");
    el.btnHwScopeAll.setAttribute("aria-pressed", handwritingScope === "all" ? "true" : "false");
  }
}

function closeHandwritingModal() {
  handwritingRequestSeq += 1;
  if (el.handwritingModal) {
    el.handwritingModal.style.display = "none";
  }
}

async function runHandwritingConversion() {
  if (!state.currentDoc || !el.handwritingModal) return;
  const seq = ++handwritingRequestSeq;
  const docId = state.currentDoc.id;
  const pageIdx = state.currentPageIdx || 0;
  const isAll = handwritingScope === "all";
  const lang = el.handwritingLanguageSelect ? el.handwritingLanguageSelect.value : (state.handwritingLanguage || "en_US");

  if (el.handwritingError) {
    el.handwritingError.style.display = "none";
    el.handwritingError.textContent = "";
  }
  if (el.handwritingStatus) {
    el.handwritingStatus.textContent = isAll ? "Converting whole notebook…" : `Converting page ${pageIdx + 1}…`;
  }
  if (el.btnHwScopePage) el.btnHwScopePage.disabled = true;
  if (el.btnHwScopeAll) el.btnHwScopeAll.disabled = true;
  if (el.handwritingLanguageSelect) el.handwritingLanguageSelect.disabled = true;
  if (el.btnHandwritingCopy) el.btnHandwritingCopy.textContent = "Copy";
  updateHandwritingActionButtons();

  try {
    const url = `/api/documents/${encodeURIComponent(docId)}/pages/${pageIdx}/handwriting${isAll ? "?all=1" : ""}`;
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ language: lang }),
    });
    const data = await res.json().catch(() => ({}));
    if (seq !== handwritingRequestSeq) return;

    if (!res.ok) {
      if (el.handwritingError) {
        el.handwritingError.textContent = data.detail || `Conversion failed (${res.status})`;
        el.handwritingError.style.display = "block";
      }
      if (el.handwritingStatus) el.handwritingStatus.textContent = "";
      return;
    }

    if (isAll) {
      const pages = Array.isArray(data.pages) ? data.pages : [];
      const nonEmpty = pages.filter((p) => (p.text || "").trim());
      const formatted = nonEmpty
        .map((p) => `## Page ${(p.page_idx || 0) + 1}\n${p.text.trim()}`)
        .join("\n\n---\n\n");
      if (el.handwritingResultText) el.handwritingResultText.value = formatted;
      if (el.handwritingStatus) {
        el.handwritingStatus.textContent = nonEmpty.length
          ? `Converted ${nonEmpty.length} of ${pages.length} page${pages.length === 1 ? "" : "s"}.`
          : "No handwriting found in this notebook.";
      }
    } else {
      const text = data.text || "";
      if (el.handwritingResultText) el.handwritingResultText.value = text;
      if (el.handwritingStatus) {
        const engineLabel = data.engine === "vision" ? "Vision AI" : "reMarkable";
        el.handwritingStatus.textContent = text.trim()
          ? `Converted with ${engineLabel}.`
          : "No handwriting found on this page.";
      }
    }
  } catch (err) {
    if (seq !== handwritingRequestSeq) return;
    if (el.handwritingError) {
      el.handwritingError.textContent = `Conversion error: ${err.message}`;
      el.handwritingError.style.display = "block";
    }
    if (el.handwritingStatus) el.handwritingStatus.textContent = "";
  } finally {
    if (seq === handwritingRequestSeq) {
      if (el.btnHwScopePage) el.btnHwScopePage.disabled = false;
      if (el.btnHwScopeAll) el.btnHwScopeAll.disabled = false;
      if (el.handwritingLanguageSelect) el.handwritingLanguageSelect.disabled = false;
      updateHandwritingActionButtons();
    }
  }
}

async function openHandwritingModal() {
  if (!state.currentDoc || !el.handwritingModal) return;
  if (!state.handwritingLanguage || !state.handwritingEngine) {
    try {
      const res = await fetch("/api/settings/vision");
      if (res.ok) {
        const conf = await res.json();
        state.handwritingEngine = conf.handwriting_engine || "remarkable";
        state.handwritingLanguage = conf.handwriting_language || "en_US";
      }
    } catch (_) {
      state.handwritingEngine = state.handwritingEngine || "remarkable";
      state.handwritingLanguage = state.handwritingLanguage || "en_US";
    }
  }
  const pageNum = (state.currentPageIdx || 0) + 1;
  if (el.handwritingModalSubtitle) {
    el.handwritingModalSubtitle.textContent = state.currentDoc.visible_name || "Notebook";
  }
  if (el.btnHwScopePage) {
    el.btnHwScopePage.textContent = `This page (${pageNum})`;
  }
  if (el.handwritingLanguageSelect) {
    if (state.handwritingLanguage) {
      el.handwritingLanguageSelect.value = state.handwritingLanguage;
    }
    el.handwritingLanguageSelect.style.display = state.handwritingEngine === "vision" ? "none" : "";
  }
  if (el.handwritingResultText) {
    el.handwritingResultText.value = "";
  }
  setHandwritingScope("page");
  el.handwritingModal.style.display = "flex";
  runHandwritingConversion();
}

if (el.btnReaderConvertText) {
  el.btnReaderConvertText.addEventListener("click", openHandwritingModal);
}
if (el.btnHandwritingClose) {
  el.btnHandwritingClose.addEventListener("click", closeHandwritingModal);
}
if (el.btnHandwritingCancel) {
  el.btnHandwritingCancel.addEventListener("click", closeHandwritingModal);
}
if (el.handwritingModal) {
  el.handwritingModal.addEventListener("click", (e) => {
    if (e.target === el.handwritingModal) closeHandwritingModal();
  });
}
if (el.btnHwScopePage) {
  el.btnHwScopePage.addEventListener("click", () => {
    if (handwritingScope !== "page") {
      setHandwritingScope("page");
      runHandwritingConversion();
    }
  });
}
if (el.btnHwScopeAll) {
  el.btnHwScopeAll.addEventListener("click", () => {
    if (handwritingScope !== "all") {
      setHandwritingScope("all");
      runHandwritingConversion();
    }
  });
}
if (el.handwritingLanguageSelect) {
  el.handwritingLanguageSelect.addEventListener("change", () => {
    runHandwritingConversion();
  });
}
if (el.handwritingResultText) {
  el.handwritingResultText.addEventListener("input", () => {
    if (el.btnHandwritingCopy) el.btnHandwritingCopy.textContent = "Copy";
    updateHandwritingActionButtons();
  });
}
if (el.btnHandwritingCopy) {
  el.btnHandwritingCopy.addEventListener("click", async () => {
    const text = el.handwritingResultText ? el.handwritingResultText.value : "";
    if (!text.trim()) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      el.handwritingResultText.select();
      document.execCommand("copy");
    }
    el.btnHandwritingCopy.textContent = "Copied";
    showToast("Converted text copied to clipboard", "success");
  });
}
if (el.btnHandwritingSave) {
  el.btnHandwritingSave.addEventListener("click", async () => {
    if (!state.currentDoc || !el.handwritingResultText) return;
    const text = el.handwritingResultText.value.trim();
    if (!text) return;
    const title = `${state.currentDoc.visible_name || "Notebook"} (text)`;
    const parentId = state.currentDoc.parent_id || "";
    el.btnHandwritingSave.disabled = true;
    el.btnHandwritingSave.textContent = "Saving…";
    try {
      const res = await fetch("/api/documents/import-markdown", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title, markdown: text, parent_id: parentId }),
      });
      if (res.ok) {
        closeHandwritingModal();
        showToast(`Saved "${title}" as a typed notebook`, "success");
        await fetchDocuments();
      } else {
        const data = await res.json().catch(() => ({}));
        if (el.handwritingError) {
          el.handwritingError.textContent = data.detail || "Failed to save typed notebook";
          el.handwritingError.style.display = "block";
        }
      }
    } catch (err) {
      if (el.handwritingError) {
        el.handwritingError.textContent = `Save error: ${err.message}`;
        el.handwritingError.style.display = "block";
      }
    } finally {
      el.btnHandwritingSave.textContent = "Save as typed notebook";
      updateHandwritingActionButtons();
    }
  });
}

// Submit New Notebook
if (el.btnNewNotebookSubmit) {
  el.btnNewNotebookSubmit.addEventListener("click", async () => {
    const title = el.newNotebookTitle ? el.newNotebookTitle.value.trim() : "";
    const parentId = el.newNotebookParent ? el.newNotebookParent.value : "";
    const content = el.newNotebookContent ? el.newNotebookContent.value : "";

    el.btnNewNotebookSubmit.disabled = true;
    el.btnNewNotebookSubmit.textContent = "Creating...";

    try {
      const res = await fetch("/api/documents/new", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: title || "Untitled Notebook",
          parent_id: parentId,
          initial_text: content,
        }),
      });

      if (res.ok) {
        const newDoc = await res.json();
        closeNewNotebookModal();
        showToast(`Notebook "${title}" created`, "success");
        await fetchDocuments();
        fetchTasks();
        openReader(newDoc.id, 0);
      } else {
        showToast("Failed to create notebook", "error");
      }
    } catch (e) {
      showToast(`Error creating notebook: ${e.message}`, "error");
    } finally {
      el.btnNewNotebookSubmit.disabled = false;
      el.btnNewNotebookSubmit.textContent = "Create Notebook";
    }
  });
}

el.taskQuickAddForm?.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = el.taskQuickInput.value.trim();
  if (!text) return;
  runTaskButton(el.btnTaskQuickAdd, "Adding…", async () => {
    await taskRequest("/api/tasks/create-item", "POST", { text, notebook_title: "Tasks" });
    if (text === el.taskQuickInput.value.trim()) el.taskQuickInput.value = "";
    showToast("Task added", "success");
    await fetchTasks();
  });
});

el.btnSyncTasksNotebook?.addEventListener("click", () => {
  runTaskButton(el.btnSyncTasksNotebook, "Updating…", async () => {
    const data = await taskRequest("/api/tasks/export-to-notebook", "POST", { notebook_title: "Tasks" });
    if (data.result.skipped) {
      showToast("Tablet notebook sync is turned off", "info");
    } else {
      showToast(`Updated the Tasks notebook with ${data.result.task_count} tasks`, "success");
      await fetchDocuments();
    }
  });
});

// --- Quick Capture Controller ---
function openQuickCapture(mode = "task") {
  state.qcMode = mode;
  updateQcModeUI();
  if (el.qcInput) {
    el.qcInput.value = "";
  }
  if (el.quickCaptureModal) {
    el.quickCaptureModal.style.display = "flex";
    setTimeout(() => {
      if (el.qcInput) el.qcInput.focus();
    }, 60);
  }
}

function closeQuickCapture() {
  if (el.quickCaptureModal) {
    el.quickCaptureModal.style.display = "none";
  }
}

function updateQcModeUI() {
  if (el.qcModeTask && el.qcModeNote) {
    if (state.qcMode === "task") {
      el.qcModeTask.classList.add("btn-primary");
      el.qcModeNote.classList.remove("btn-primary");
      if (el.qcNoteOptions) el.qcNoteOptions.style.display = "none";
      if (el.qcInput) el.qcInput.placeholder = "What's on your mind? (Press Ctrl+Enter to save to 'Tasks' notebook)";
    } else {
      el.qcModeNote.classList.add("btn-primary");
      el.qcModeTask.classList.remove("btn-primary");
      if (el.qcNoteOptions) el.qcNoteOptions.style.display = "block";
      if (el.qcInput) el.qcInput.placeholder = "Write a quick note... (Press Ctrl+Enter to save to 'Quick Notes')";
    }
  }
}

async function handleQuickCaptureSubmit() {
  if (!el.qcInput) return;
  const text = el.qcInput.value.trim();
  if (!text) return;

  const isTask = state.qcMode === "task";
  const notebookTitle = isTask
    ? "Tasks"
    : (el.qcNotebookTitle ? el.qcNotebookTitle.value.trim() || "Quick Notes" : "Quick Notes");

  if (el.btnModalQcSave) {
    el.btnModalQcSave.disabled = true;
    el.btnModalQcSave.textContent = "Saving...";
  }

  try {
    const res = await fetch("/api/notes/quick-capture", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text,
        is_task: isTask,
        notebook_title: notebookTitle,
      }),
    });
    if (res.ok) {
      closeQuickCapture();
      showToast(isTask ? "Task captured and saved to tablet" : "Note saved to Quick Notes", "success");
      if (isTask) {
        await fetchTasks();
      } else {
        await fetchDocuments();
      }
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(`Capture failed: ${err.detail || "Server error"}`, "error");
    }
  } catch (err) {
    showToast(`Capture error: ${err.message}`, "error");
  } finally {
    if (el.btnModalQcSave) {
      el.btnModalQcSave.disabled = false;
      el.btnModalQcSave.textContent = "Save to Tablet";
    }
  }
}

if (el.btnModalQcClose) {
  el.btnModalQcClose.addEventListener("click", closeQuickCapture);
}
if (el.btnModalQcCancel) {
  el.btnModalQcCancel.addEventListener("click", closeQuickCapture);
}
if (el.btnModalQcSave) {
  el.btnModalQcSave.addEventListener("click", handleQuickCaptureSubmit);
}
if (el.qcModeTask) {
  el.qcModeTask.addEventListener("click", () => {
    state.qcMode = "task";
    updateQcModeUI();
    if (el.qcInput) el.qcInput.focus();
  });
}
if (el.qcModeNote) {
  el.qcModeNote.addEventListener("click", () => {
    state.qcMode = "note";
    updateQcModeUI();
    if (el.qcInput) el.qcInput.focus();
  });
}
if (el.qcInput) {
  el.qcInput.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      handleQuickCaptureSubmit();
    }
  });
}

// --- Dropdown Viewport Clamping & Modal Scroll Lock ---
function positionDropdownInViewport(menu, margin = 8) {
  if (!menu) return;
  menu.style.left = "";
  menu.style.right = "";
  menu.style.transformOrigin = "";

  const parent = menu.offsetParent;
  if (!parent) return;
  const parentRect = parent.getBoundingClientRect();
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const width = menu.offsetWidth;
  const baseLeft = parentRect.left + parent.clientLeft;
  const naturalLeft = baseLeft + menu.offsetLeft;
  const naturalRight = naturalLeft + width;

  if (naturalLeft >= margin && naturalRight <= vw - margin) return;

  // Flip horizontal anchor to the side with room, then clamp if still outside viewport.
  if (naturalLeft < margin) {
    menu.style.left = "0px";
    menu.style.right = "auto";
    menu.style.transformOrigin = "top left";
  } else {
    menu.style.right = "0px";
    menu.style.left = "auto";
    menu.style.transformOrigin = "top right";
  }

  const flippedLeft = baseLeft + menu.offsetLeft;
  const flippedRight = flippedLeft + width;
  if (flippedLeft < margin || flippedRight > vw - margin) {
    const clampedViewportLeft = Math.max(margin, Math.min(flippedLeft, vw - margin - width));
    menu.style.left = `${clampedViewportLeft - baseLeft}px`;
    menu.style.right = "auto";
  }
}

let _lockedScrollY = null;
function syncModalScrollLock() {
  const hasOpenModal = Array.from(document.querySelectorAll(".modal-backdrop, .bottom-sheet-backdrop")).some(
    (backdrop) => backdrop.style.display !== "none" && getComputedStyle(backdrop).display !== "none"
  ) || Boolean(document.querySelector("dialog[open]"));

  if (hasOpenModal) {
    if (_lockedScrollY === null) {
      _lockedScrollY = window.scrollY || document.documentElement.scrollTop || 0;
      document.body.style.top = _lockedScrollY ? `-${_lockedScrollY}px` : "0px";
    }
    document.documentElement.classList.add("modal-open");
    document.body.classList.add("modal-open");
  } else if (_lockedScrollY !== null || document.body.classList.contains("modal-open")) {
    const restoreY = _lockedScrollY || 0;
    _lockedScrollY = null;
    document.documentElement.classList.remove("modal-open");
    document.body.classList.remove("modal-open");
    document.body.style.top = "";
    if (restoreY) {
      window.scrollTo(0, restoreY);
    }
  }
}

if (typeof MutationObserver !== "undefined" && typeof document !== "undefined") {
  const _modalObserver = new MutationObserver(syncModalScrollLock);
  document.querySelectorAll(".modal-backdrop, .bottom-sheet-backdrop, dialog").forEach((node) => {
    _modalObserver.observe(node, { attributes: true, attributeFilter: ["style", "open", "class"] });
  });
  syncModalScrollLock();
}

window.addEventListener("resize", () => {
  [el.newItemDropdown, el.folderOptionsMenu, el.readerMoreMenuDesktop].forEach((menu) => {
    if (menu && menu.style.display && menu.style.display !== "none") {
      positionDropdownInViewport(menu);
    }
  });
  document.querySelectorAll(".card-menu-dropdown").forEach((menu) => {
    if (menu.style.display && menu.style.display !== "none") {
      positionDropdownInViewport(menu);
    }
  });
});

// --- Split Button for Creation ---
if (el.btnNewDropdownToggle && el.newItemDropdown) {
  el.btnNewDropdownToggle.addEventListener("click", (e) => {
    e.stopPropagation();
    const isVisible = el.newItemDropdown.style.display === "flex";
    el.newItemDropdown.style.display = isVisible ? "none" : "flex";
    if (!isVisible) positionDropdownInViewport(el.newItemDropdown);
  });
}

document.addEventListener("click", (e) => {
  if (el.newItemDropdown && !e.target.closest("#new-item-split-btn")) {
    el.newItemDropdown.style.display = "none";
  }
  if (el.folderOptionsMenu && !e.target.closest("#folder-options-container")) {
    el.folderOptionsMenu.style.display = "none";
  }
  if (el.readerMoreMenuDesktop && !e.target.closest(".reader-more-container")) {
    el.readerMoreMenuDesktop.style.display = "none";
  }
});

if (el.menuNewNote) {
  el.menuNewNote.addEventListener("click", () => {
    if (el.newItemDropdown) el.newItemDropdown.style.display = "none";
    if (el.btnNewNotebook) el.btnNewNotebook.click();
  });
}

if (el.menuQuickCapture) {
  el.menuQuickCapture.addEventListener("click", () => {
    if (el.newItemDropdown) el.newItemDropdown.style.display = "none";
    openQuickCapture();
  });
}

if (el.menuNewFolder) {
  el.menuNewFolder.addEventListener("click", () => {
    if (el.newItemDropdown) el.newItemDropdown.style.display = "none";
    openNewFolderModal();
  });
}

if (el.menuBulkImport) {
  el.menuBulkImport.addEventListener("click", () => {
    if (el.newItemDropdown) el.newItemDropdown.style.display = "none";
    openBulkImportModal();
  });
}

// --- Bulk Import Controller ---
async function openBulkImportModal() {
  if (!el.bulkImportModal) return;
  if (el.bulkImportFiles) el.bulkImportFiles.value = "";
  if (el.bulkImportFileCount) el.bulkImportFileCount.textContent = "0 files selected";
  if (el.bulkImportStatus) el.bulkImportStatus.style.display = "none";
  if (el.btnBulkImportSubmit) el.btnBulkImportSubmit.disabled = true;

  if (el.bulkImportFolder) {
    el.bulkImportFolder.innerHTML = `<option value="">(Home / Root)</option>`;
    try {
      const res = await fetch("/api/folders");
      if (res.ok) {
        const folders = await res.json();
        folders.forEach((f) => {
          const opt = document.createElement("option");
          opt.value = f.id;
          const prefix = f.depth > 0 ? "— ".repeat(f.depth) : "";
          opt.textContent = `${prefix}${f.visible_name || f.name || "Untitled Folder"}`;
          if (f.id === state.currentFolder) opt.selected = true;
          el.bulkImportFolder.appendChild(opt);
        });
      }
    } catch (err) {
      console.debug("Failed to load folders for bulk import", err);
    }
  }

  el.bulkImportModal.style.display = "flex";
}

function closeBulkImportModal() {
  if (!el.bulkImportModal) return;
  el.bulkImportModal.style.display = "none";
}

if (el.btnBulkImportClose) el.btnBulkImportClose.addEventListener("click", closeBulkImportModal);
if (el.btnBulkImportCancel) el.btnBulkImportCancel.addEventListener("click", closeBulkImportModal);
if (el.bulkImportModal) {
  el.bulkImportModal.addEventListener("click", (e) => {
    if (e.target === el.bulkImportModal) closeBulkImportModal();
  });
}

if (el.bulkImportFiles) {
  el.bulkImportFiles.addEventListener("change", () => {
    const count = el.bulkImportFiles.files ? el.bulkImportFiles.files.length : 0;
    if (el.bulkImportFileCount) {
      el.bulkImportFileCount.textContent = count === 1 ? "1 file selected" : `${count} files selected`;
    }
    if (el.btnBulkImportSubmit) {
      el.btnBulkImportSubmit.disabled = count === 0;
    }
  });
}

if (el.btnBulkImportSubmit) {
  el.btnBulkImportSubmit.addEventListener("click", async () => {
    const files = el.bulkImportFiles.files;
    if (!files || files.length === 0) return;

    el.btnBulkImportSubmit.disabled = true;
    if (el.bulkImportStatus) {
      el.bulkImportStatus.style.display = "block";
      el.bulkImportStatus.style.color = "var(--text-primary)";
      el.bulkImportStatus.textContent = `Importing ${files.length} file(s)... This may take a moment for conversions.`;
    }

    const formData = new FormData();
    for (let i = 0; i < files.length; i++) {
      formData.append("files", files[i]);
    }
    formData.append("quality_stop", document.getElementById("bulk-import-quality")?.value || "3");
    formData.append("device", el.bulkImportDevice ? el.bulkImportDevice.value : "none");
    formData.append("parent_id", el.bulkImportFolder ? el.bulkImportFolder.value : "");

    try {
      const res = await fetch("/api/documents/bulk-import", {
        method: "POST",
        body: formData,
      });
      const data = await res.json();
      if (res.ok && data.ok) {
        if (el.bulkImportStatus) {
          el.bulkImportStatus.style.color = "var(--accent)";
          el.bulkImportStatus.textContent = `✓ Successfully imported ${data.imported_count} file(s)!`;
        }
        await fetchDocuments();
        setTimeout(() => {
          closeBulkImportModal();
        }, 1200);
      } else {
        const errMsg = data.detail || (data.errors && data.errors[0]?.error) || "Import failed";
        if (el.bulkImportStatus) {
          el.bulkImportStatus.style.color = "var(--danger)";
          el.bulkImportStatus.textContent = `Error: ${errMsg}`;
        }
        el.btnBulkImportSubmit.disabled = false;
      }
    } catch (err) {
      if (el.bulkImportStatus) {
        el.bulkImportStatus.style.color = "var(--danger)";
        el.bulkImportStatus.textContent = `Network error: ${err.message}`;
      }
      el.btnBulkImportSubmit.disabled = false;
    }
  });
}

// --- Command Palette Controller (Cmd+K / Ctrl+K) ---
const APP_COMMANDS = [
  {
    id: "highlights",
    icon: ICONS.notebook,
    title: "Highlights",
    desc: "Everything you've highlighted, across all books",
    action: () => openHighlightsModal(),
  },
  {
    id: "new-note",
    icon: ICONS.notebook,
    title: "New Notebook",
    desc: "Create a blank note or import Markdown",
    action: () => { if (el.btnNewNotebook) el.btnNewNotebook.click(); },
  },
  {
    id: "new-folder",
    icon: ICONS.folder,
    title: "New Folder",
    desc: "Create a new folder or subfolder",
    action: () => openNewFolderModal(),
  },
  {
    id: "bulk-import",
    icon: ICONS.download,
    title: "Bulk Import Files",
    desc: "Upload multiple PDF, EPUB, or Markdown files",
    action: () => openBulkImportModal(),
  },
  {
    id: "quick-capture",
    icon: ICONS.quickCapture,
    title: "Quick Capture",
    desc: "Instantly capture an action item or note",
    action: () => openQuickCapture("task"),
  },
  {
    id: "sync-now",
    icon: ICONS.sync,
    title: "Sync with Cloud",
    desc: "Trigger live background synchronization",
    action: () => { if (el.btnSyncNow) el.btnSyncNow.click(); },
  },
  {
    id: "open-tasks",
    icon: ICONS.tasks,
    title: "Open Tasks",
    desc: "View consolidated action items across notebooks",
    action: () => { if (el.btnTasksToggle) el.btnTasksToggle.click(); },
  },
  {
    id: "settings",
    icon: ICONS.settings,
    title: "Settings & AI OCR",
    desc: "Configure Vision providers and MCP integrations",
    action: () => { if (el.btnSettingsToggle) el.btnSettingsToggle.click(); },
  },
  {
    id: "toggle-theme",
    icon: ICONS.theme,
    title: "Toggle Theme (Dark / Light / Auto)",
    desc: "Switch between dark, light, or auto system theme",
    action: () => { if (el.btnThemeToggle) el.btnThemeToggle.click(); },
  },
  {
    id: "optimize-pro",
    icon: ICONS.optimize,
    title: "Optimize for reMarkable",
    desc: "Convert a comic or heavy document for reMarkable",
    action: () => { if (el.btnOpenConverter) el.btnOpenConverter.click(); },
  },
  {
    id: "view-grid",
    icon: ICONS.grid,
    title: "Grid View",
    desc: "Switch library display to grid view",
    action: () => setViewMode("grid"),
  },
  {
    id: "view-list",
    icon: ICONS.list,
    title: "List View",
    desc: "Switch library display to compact list view",
    action: () => setViewMode("list"),
  },
];

let commandPaletteItems = [];
let commandPaletteSelectedIndex = 0;

function openCommandPalette() {
  if (!el.commandPaletteModal) return;
  el.commandPaletteModal.style.display = "flex";
  if (el.commandPaletteInput) {
    el.commandPaletteInput.value = "";
    el.commandPaletteInput.focus();
  }
  renderCommandPaletteResults("");
}

function closeCommandPalette() {
  if (!el.commandPaletteModal) return;
  el.commandPaletteModal.style.display = "none";
}

function renderCommandPaletteResults(query) {
  if (!el.commandPaletteResults) return;
  const q = (query || "").trim().toLowerCase();

  const matchedCommands = APP_COMMANDS.filter((cmd) =>
    !q || cmd.title.toLowerCase().includes(q) || cmd.desc.toLowerCase().includes(q)
  );

  const allDocs = (state.allDocs || []).filter((d) => d.parent_id !== "trash");
  const matchedDocs = q ? allDocs.filter((d) =>
    (d.visible_name || "").toLowerCase().includes(q)
  ).slice(0, 15) : allDocs.slice(0, 8);

  commandPaletteItems = [];
  let html = "";

  if (matchedCommands.length > 0) {
    html += `<div class="command-section-title">Commands & Actions</div>`;
    matchedCommands.forEach((cmd) => {
      const idx = commandPaletteItems.length;
      commandPaletteItems.push({ type: "command", data: cmd });
      html += `
        <div class="command-item ${idx === 0 ? 'selected' : ''}" data-idx="${idx}">
          <div class="command-item-left">
            <span class="command-item-icon">${cmd.icon}</span>
            <div style="display: flex; flex-direction: column;">
              <span class="command-item-title">${escapeHtml(cmd.title)}</span>
              <span class="command-item-desc">${escapeHtml(cmd.desc)}</span>
            </div>
          </div>
          <span style="font-size: 0.75rem; color: var(--text-muted);">Action</span>
        </div>
      `;
    });
  }

  if (matchedDocs.length > 0) {
    html += `<div class="command-section-title">Documents & Notebooks</div>`;
    matchedDocs.forEach((doc) => {
      const idx = commandPaletteItems.length;
      commandPaletteItems.push({ type: "doc", data: doc });
      const isFolder = doc.type === "CollectionType";
      const icon = isFolder ? ICONS.folder : (doc.file_type === "pdf" ? ICONS.pdf : (doc.file_type === "epub" ? ICONS.epub : ICONS.notebook));
      const meta = isFolder ? "Folder" : `${doc.page_count || 1} pages`;
      html += `
        <div class="command-item ${idx === 0 && matchedCommands.length === 0 ? 'selected' : ''}" data-idx="${idx}">
          <div class="command-item-left">
            <span class="command-item-icon">${icon}</span>
            <div style="display: flex; flex-direction: column;">
              <span class="command-item-title">${escapeHtml(doc.visible_name)}</span>
              <span class="command-item-desc">${meta}</span>
            </div>
          </div>
          <span style="font-size: 0.75rem; color: var(--text-muted);">${isFolder ? 'Open Folder' : 'Open Reader'}</span>
        </div>
      `;
    });
  }

  if (commandPaletteItems.length === 0) {
    html = `<div style="padding: 2rem 1rem; text-align: center; color: var(--text-muted); font-size: 0.88rem;">No matching commands or files found</div>`;
  }

  el.commandPaletteResults.innerHTML = html;
  commandPaletteSelectedIndex = 0;

  el.commandPaletteResults.querySelectorAll(".command-item").forEach((itemEl) => {
    itemEl.addEventListener("click", () => {
      const idx = parseInt(itemEl.getAttribute("data-idx"), 10);
      executeCommandPaletteItem(idx);
    });
  });
}

function updateCommandPaletteHighlight() {
  if (!el.commandPaletteResults) return;
  const items = el.commandPaletteResults.querySelectorAll(".command-item");
  items.forEach((itemEl, idx) => {
    itemEl.classList.toggle("selected", idx === commandPaletteSelectedIndex);
    if (idx === commandPaletteSelectedIndex) {
      itemEl.scrollIntoView({ block: "nearest" });
    }
  });
}

function executeCommandPaletteItem(idx) {
  const item = commandPaletteItems[idx];
  if (!item) return;
  closeCommandPalette();
  if (item.type === "command") {
    item.data.action();
  } else if (item.type === "doc") {
    const doc = item.data;
    if (doc.type === "CollectionType") {
      state.folderPath.push({ id: doc.id, name: doc.visible_name });
      navigateToFolder(doc.id);
    } else {
      openReader(doc.id);
    }
  }
}

// Global keyboard shortcut
window.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    if (el.commandPaletteModal && el.commandPaletteModal.style.display === "flex") {
      closeCommandPalette();
    } else {
      openCommandPalette();
    }
    return;
  }

  if (el.commandPaletteModal && el.commandPaletteModal.style.display === "flex") {
    if (e.key === "Escape") {
      e.preventDefault();
      closeCommandPalette();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (commandPaletteItems.length > 0) {
        commandPaletteSelectedIndex = (commandPaletteSelectedIndex + 1) % commandPaletteItems.length;
        updateCommandPaletteHighlight();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (commandPaletteItems.length > 0) {
        commandPaletteSelectedIndex = (commandPaletteSelectedIndex - 1 + commandPaletteItems.length) % commandPaletteItems.length;
        updateCommandPaletteHighlight();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      executeCommandPaletteItem(commandPaletteSelectedIndex);
    }
  }
});

if (el.commandPaletteInput) {
  el.commandPaletteInput.addEventListener("input", (e) => {
    renderCommandPaletteResults(e.target.value);
  });
}

if (el.commandPaletteModal) {
  el.commandPaletteModal.addEventListener("click", (e) => {
    if (e.target === el.commandPaletteModal) closeCommandPalette();
  });
}

// --- MCP Tabs & Copy Buttons ---
document.querySelectorAll(".mcp-tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".mcp-tab-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const tab = btn.dataset.tab;
    const panelLocal = document.getElementById("mcp-panel-local");
    const panelSse = document.getElementById("mcp-panel-network-sse");
    const panelClaude = document.getElementById("mcp-panel-network-claude");
    if (panelLocal) panelLocal.style.display = tab === "local" ? "block" : "none";
    if (panelSse) panelSse.style.display = tab === "network-sse" ? "block" : "none";
    if (panelClaude) panelClaude.style.display = tab === "network-claude" ? "block" : "none";
  });
});

function setupCopyBtn(btn, textSourceId) {
  if (!btn) return;
  btn.addEventListener("click", () => {
    const elTarget = document.getElementById(textSourceId);
    if (!elTarget) return;
    const text = elTarget.innerText;
    navigator.clipboard.writeText(text).then(() => {
      const origHtml = btn.innerHTML;
      btn.innerHTML = `${ICONS.check}<span>Copied!</span>`;
      setTimeout(() => { btn.innerHTML = origHtml; }, 1500);
    });
  });
}

setupCopyBtn(el.btnCopyMcpConfig, "mcp-config-snippet");
setupCopyBtn(el.btnCopyMcpSse, "mcp-config-sse-snippet");
setupCopyBtn(el.btnCopyMcpSsh, "mcp-config-ssh-snippet");
setupCopyBtn(el.btnCopyMcpProxy, "mcp-config-proxy-snippet");
setupCopyBtn(el.btnCopyMcpUrl, "mcp-http-url");

// --- Settings: Rescan & Re-index Library ---
if (el.btnSettingsRescanLibrary) {
  el.btnSettingsRescanLibrary.addEventListener("click", async () => {
    el.btnSettingsRescanLibrary.disabled = true;
    const origHtml = el.btnSettingsRescanLibrary.innerHTML;
    el.btnSettingsRescanLibrary.innerHTML = `<span class="reader-page-spinner" style="margin-right: 0.25rem;">${ICONS.sync}</span><span>Rescanning...</span>`;
    if (el.settingsRescanStatus) {
      el.settingsRescanStatus.style.display = "block";
      el.settingsRescanStatus.style.color = "var(--text-muted)";
      el.settingsRescanStatus.textContent = "Scanning documents and rebuilding index (respecting excluded folders)...";
    }

    try {
      const res = await fetch("/api/settings/rescan", { method: "POST" });
      const data = await res.json();
      if (res.ok && data.ok) {
        if (el.settingsRescanStatus) {
          el.settingsRescanStatus.style.color = "var(--accent)";
          el.settingsRescanStatus.textContent = `✓ ${data.message}`;
        }
        await fetchDocuments();
        await fetchTasks();
        await updateSettingsSystemStats();
      } else {
        throw new Error(data.detail || "Rescan failed");
      }
    } catch (e) {
      if (el.settingsRescanStatus) {
        el.settingsRescanStatus.style.color = "var(--danger)";
        el.settingsRescanStatus.textContent = `✕ Rescan error: ${e.message}`;
      }
    } finally {
      el.btnSettingsRescanLibrary.disabled = false;
      el.btnSettingsRescanLibrary.innerHTML = origHtml;
    }
  });
}

// --- External Task Sync Controller (Google Tasks, Todoist, Notion) ---
const taskSyncState = {
  config: null,
  activeProviderTab: "todoist",
  listsCache: { todoist: null, google_tasks: null, notion: null },
  listsLoading: { todoist: false, google_tasks: false, notion: false },
  docs: [],
  folders: [],
};

const TS_PROVIDER_LABELS = {
  todoist: "Todoist",
  google_tasks: "Google Tasks",
  notion: "Notion",
};

const TS_DEFAULT_FOLDERS = {
  todoist: "Todoist",
  google_tasks: "Google Tasks",
  notion: "Notion",
};

async function loadTaskSyncSettings() {
  try {
    const res = await fetch("/api/task-sync/config");
    if (!res.ok) return;
    const cfg = await res.json();
    const routingChanged = Boolean(cfg.handwritten_routing?.enabled) !== Boolean(taskSyncState.config?.handwritten_routing?.enabled);
    taskSyncState.config = cfg;
    if (routingChanged && tasksSnapshot && state.currentView === "tasks") renderTasks();

    // Default active tab to the first connected provider (Todoist first if connected)
    const connectedOrder = ["todoist", "google_tasks", "notion"];
    const firstConnected = connectedOrder.find((k) => cfg.providers?.[k]?.connected);
    if (firstConnected && !cfg.providers?.[taskSyncState.activeProviderTab]?.connected) {
      taskSyncState.activeProviderTab = firstConnected;
    }

    renderTaskSyncUI(cfg);
    await loadTaskSyncLibraryOptions();

    // Auto-load remote lists for the active connected provider (and default routing provider if different)
    const toLoad = new Set();
    if (cfg.providers?.[taskSyncState.activeProviderTab]?.connected) {
      toLoad.add(taskSyncState.activeProviderTab);
    }
    const defProv = cfg.handwritten_routing?.default_target?.provider || firstConnected;
    if (defProv && cfg.providers?.[defProv]?.connected) {
      toLoad.add(defProv);
    }
    for (const prov of toLoad) {
      await ensureProviderListsLoaded(prov, false);
    }
    renderProjectsTablePanel();
    syncDefaultRoutingListOptions();
  } catch (err) {
    console.error("Failed loading task sync config", err);
  }
}

async function ensureProviderListsLoaded(provider, force = false) {
  if (!provider || !taskSyncState.config?.providers?.[provider]?.connected) return [];
  if (!force && Array.isArray(taskSyncState.listsCache[provider])) {
    return taskSyncState.listsCache[provider];
  }
  taskSyncState.listsLoading[provider] = true;
  if (provider === taskSyncState.activeProviderTab) renderProjectsTablePanel();
  try {
    const res = await fetch(`/api/task-sync/providers/${encodeURIComponent(provider)}/lists`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    taskSyncState.listsCache[provider] = Array.isArray(data) ? data : [];
    return taskSyncState.listsCache[provider];
  } catch (err) {
    console.warn(`Failed loading ${provider} lists:`, err);
    if (force) showToast(`Could not load ${TS_PROVIDER_LABELS[provider]} lists: ${err.message}`, "error");
    return taskSyncState.listsCache[provider] || [];
  } finally {
    taskSyncState.listsLoading[provider] = false;
    if (provider === taskSyncState.activeProviderTab) renderProjectsTablePanel();
    syncDefaultRoutingListOptions();
  }
}

async function loadTaskSyncLibraryOptions() {
  try {
    const [docsRes, foldersRes] = await Promise.all([
      fetch("/api/documents?file_type=notebook&all=true"),
      fetch("/api/folders"),
    ]);
    if (docsRes.ok) {
      const d = await docsRes.json();
      taskSyncState.docs = Array.isArray(d) ? d : (d.documents || []);
    }
    if (foldersRes.ok) {
      const f = await foldersRes.json();
      taskSyncState.folders = Array.isArray(f) ? f : (f.folders || []);
    }
    populateOverrideTargetOptions();
  } catch (err) {
    console.debug("Could not load library options for routing overrides", err);
  }
}

function populateOverrideTargetOptions() {
  const typeSel = document.getElementById("ts-ov-target-type");
  const docSel = document.getElementById("ts-ov-doc-select");
  if (!typeSel || !docSel) return;
  const kind = typeSel.value || "document";
  const items = kind === "folder" ? taskSyncState.folders : taskSyncState.docs;
  docSel.innerHTML = `<option value="">Select ${kind === "folder" ? "folder" : "notebook"}...</option>` +
    items.map((item) => {
      const label = kind === "folder" ? (item.path || item.visible_name) : item.visible_name;
      return `<option value="${escapeHtml(item.id)}" data-name="${escapeHtml(label)}">${escapeHtml(label)}</option>`;
    }).join("");
}

function renderTaskSyncUI(cfg) {
  const elEnabled = document.getElementById("ts-enabled");
  const elInterval = document.getElementById("ts-interval");
  const elStatus = document.getElementById("ts-status-line");
  if (elEnabled) elEnabled.checked = !!cfg.enabled;
  if (elInterval) elInterval.value = String(cfg.sync_interval_minutes || 5);
  if (elStatus) {
    if (cfg.last_sync_at) {
      const dt = new Date(cfg.last_sync_at * 1000).toLocaleString();
      elStatus.textContent = cfg.last_error
        ? `Last synced ${dt} (warning: ${cfg.last_error})`
        : `Last synced ${dt}.`;
      elStatus.style.color = cfg.last_error ? "var(--danger)" : "";
    } else {
      elStatus.textContent = "Not synced yet.";
      elStatus.style.color = "";
    }
  }

  // Providers
  const p = cfg.providers || {};
  const setBadge = (id, connected, label) => {
    const b = document.getElementById(id);
    if (!b) return;
    b.textContent = connected ? (label || "Connected") : "Not connected";
    b.classList.toggle("connected", !!connected);
  };

  const td = p.todoist || {};
  const elTdEnabled = document.getElementById("ts-todoist-enabled");
  const elTdToken = document.getElementById("ts-todoist-token");
  if (elTdEnabled) elTdEnabled.checked = !!td.enabled;
  if (elTdToken) {
    elTdToken.value = "";
    elTdToken.placeholder = td.api_token_set ? `Saved (${td.api_token_masked}) — enter new to replace` : "Paste Todoist API token...";
  }
  setBadge("ts-todoist-badge", td.connected, td.enabled ? "Connected" : "Token saved");

  const nt = p.notion || {};
  const elNtEnabled = document.getElementById("ts-notion-enabled");
  const elNtToken = document.getElementById("ts-notion-token");
  if (elNtEnabled) elNtEnabled.checked = !!nt.enabled;
  if (elNtToken) {
    elNtToken.value = "";
    elNtToken.placeholder = nt.api_token_set ? `Saved (${nt.api_token_masked}) — enter new to replace` : "ntn_... or secret_...";
  }
  setBadge("ts-notion-badge", nt.connected, nt.enabled ? "Connected" : "Token saved");

  const gg = p.google_tasks || {};
  const elGgEnabled = document.getElementById("ts-google-enabled");
  const elGgClientId = document.getElementById("ts-google-client-id");
  const elGgSecret = document.getElementById("ts-google-client-secret");
  const elGgRedirect = document.getElementById("ts-google-redirect-uri");
  if (elGgEnabled) elGgEnabled.checked = !!gg.enabled;
  if (elGgClientId) elGgClientId.value = gg.client_id || "";
  if (elGgSecret) {
    elGgSecret.value = "";
    elGgSecret.placeholder = gg.client_secret_set ? `Saved (${gg.client_secret_masked}) — enter new to replace` : "GOCSPX-...";
  }
  if (elGgRedirect) {
    elGgRedirect.value = gg.redirect_uri || `${window.location.origin}/api/task-sync/google/callback`;
  }
  setBadge("ts-google-badge", gg.connected, gg.enabled ? "Connected" : "Authorized");

  // Consolidated task list routing
  const r = cfg.handwritten_routing || {};
  const elREnabled = document.getElementById("ts-routing-enabled");
  const elRCap = document.getElementById("ts-routing-push-captured");
  const elRTyped = document.getElementById("ts-routing-push-typed");
  const elDefProv = document.getElementById("ts-default-provider");
  const elRoutingBody = document.getElementById("ts-routing-body");
  if (elREnabled) elREnabled.checked = !!r.enabled;
  if (elRCap) elRCap.checked = r.push_captured !== false;
  if (elRTyped) elRTyped.checked = r.push_typed !== false;
  if (elRoutingBody) elRoutingBody.classList.toggle("ts-routing-dimmed", !r.enabled);

  const firstConnected = ["todoist", "google_tasks", "notion"].find((k) => p[k]?.connected) || "todoist";
  if (elDefProv) elDefProv.value = r.default_target?.provider || firstConnected;

  renderProviderTabs();
  renderProjectsTablePanel();
  syncDefaultRoutingListOptions();
  renderRoutingOverridesContainer();
}

function renderProviderTabs() {
  const cfg = taskSyncState.config;
  if (!cfg) return;
  const lists = cfg.synced_lists || [];
  document.querySelectorAll("#ts-projects-tabs .ts-provider-tab").forEach((btn) => {
    const prov = btn.dataset.provider;
    const isConnected = !!cfg.providers?.[prov]?.connected;
    const activeCount = lists.filter((sl) => sl.provider === prov && sl.enabled).length;
    btn.classList.toggle("active", prov === taskSyncState.activeProviderTab);
    const dot = document.getElementById(`ts-tab-dot-${prov}`);
    if (dot) dot.classList.toggle("connected", isConnected);
    const cnt = document.getElementById(`ts-tab-count-${prov}`);
    if (cnt) cnt.textContent = activeCount > 0 ? `(${activeCount})` : "";
  });
}

function renderProjectsTablePanel() {
  const cfg = taskSyncState.config;
  const wrap = document.getElementById("ts-projects-table-wrap");
  if (!cfg || !wrap) return;

  const prov = taskSyncState.activeProviderTab || "todoist";
  const provLabel = TS_PROVIDER_LABELS[prov] || prov;
  const provCfg = cfg.providers?.[prov] || {};

  // Update single folder toggle for active provider
  const elUseFolder = document.getElementById("ts-provider-use-folder");
  const elUseFolderLabel = document.getElementById("ts-provider-use-folder-label");
  const elFolderName = document.getElementById("ts-provider-folder-name");
  if (elUseFolderLabel) elUseFolderLabel.textContent = `Keep all ${provLabel} notebooks in one folder`;
  if (elUseFolder) elUseFolder.checked = !!provCfg.use_folder;
  if (elFolderName) {
    elFolderName.value = provCfg.folder_name || TS_DEFAULT_FOLDERS[prov] || provLabel;
    elFolderName.placeholder = TS_DEFAULT_FOLDERS[prov] || provLabel;
    elFolderName.style.display = provCfg.use_folder ? "" : "none";
  }

  renderProviderTabs();

  if (!provCfg.connected) {
    wrap.innerHTML = `<p class="form-hint" style="margin: 0.75rem 0;">Connect ${escapeHtml(provLabel)} above to view and select projects/lists.</p>`;
    return;
  }

  if (taskSyncState.listsLoading[prov] && !Array.isArray(taskSyncState.listsCache[prov])) {
    wrap.innerHTML = `<p class="form-hint" style="margin: 0.75rem 0;">Loading ${escapeHtml(provLabel)} projects...</p>`;
    return;
  }

  const remoteLists = taskSyncState.listsCache[prov] || [];
  const configuredMap = new Map();
  (cfg.synced_lists || []).forEach((sl) => {
    if (sl.provider === prov) configuredMap.set(sl.external_list_id, sl);
  });

  // Merge remote lists with any previously configured list that might not be in remoteLists
  const rows = remoteLists.map((rl) => ({
    id: rl.id,
    name: rl.name,
    is_inbox: !!rl.metadata?.is_inbox,
    configured: configuredMap.get(rl.id) || null,
  }));
  configuredMap.forEach((sl, lid) => {
    if (!rows.some((r) => r.id === lid)) {
      rows.push({ id: lid, name: sl.external_list_name || lid, is_inbox: false, configured: sl });
    }
  });

  if (!rows.length) {
    wrap.innerHTML = `<p class="form-hint" style="margin: 0.75rem 0;">No projects or lists found in ${escapeHtml(provLabel)}. Click <strong>Refresh Lists</strong> to try again.</p>`;
    return;
  }

  wrap.innerHTML = `
    <table class="ts-projects-table">
      <thead>
        <tr>
          <th>${prov === "todoist" ? "Todoist Project" : (prov === "notion" ? "Notion Database" : "Google Task List")}</th>
          <th>Sync to Tablet</th>
          <th>Notebook Name</th>
        </tr>
      </thead>
      <tbody>
        ${rows.map((row) => {
          const sl = row.configured;
          const mode = (sl && sl.enabled) ? (sl.target_mode || "consolidated") : "off";
          const nbTitle = sl?.notebook_title || row.name;
          const isDedicated = mode === "dedicated";
          const isActive = mode !== "off";
          return `
            <tr class="${isActive ? "ts-row-active" : ""}" data-list-id="${escapeHtml(row.id)}" data-list-name="${escapeHtml(row.name)}">
              <td>
                <div class="ts-project-name-cell">
                  <span>${escapeHtml(row.name)}</span>
                  ${row.is_inbox ? `<span class="ts-status-pill">Inbox</span>` : ""}
                </div>
              </td>
              <td>
                <select class="modal-input ts-row-select">
                  <option value="off" ${mode === "off" ? "selected" : ""}>Off</option>
                  <option value="dedicated" ${mode === "dedicated" ? "selected" : ""}>Create notebook</option>
                  <option value="consolidated" ${mode === "consolidated" ? "selected" : ""}>Add to Tasks</option>
                </select>
              </td>
              <td>
                ${isDedicated
                  ? `<input type="text" class="modal-input ts-row-title-input" value="${escapeHtml(nbTitle)}" placeholder="${escapeHtml(row.name)}">`
                  : `<span class="form-hint">${mode === "consolidated" ? 'Merged into "Tasks"' : "—"}</span>`
                }
              </td>
            </tr>
          `;
        }).join("")}
      </tbody>
    </table>
  `;

  wrap.querySelectorAll("tbody tr").forEach((tr) => {
    const listId = tr.dataset.listId;
    const listName = tr.dataset.listName;
    const sel = tr.querySelector(".ts-row-select");
    sel?.addEventListener("change", (ev) => {
      const val = ev.target.value;
      cfg.synced_lists = cfg.synced_lists || [];
      const existingIdx = cfg.synced_lists.findIndex((x) => x.provider === prov && x.external_list_id === listId);
      if (val === "off") {
        if (existingIdx >= 0) cfg.synced_lists.splice(existingIdx, 1);
      } else {
        if (existingIdx >= 0) {
          cfg.synced_lists[existingIdx].enabled = true;
          cfg.synced_lists[existingIdx].target_mode = val;
          if (!cfg.synced_lists[existingIdx].notebook_title) {
            cfg.synced_lists[existingIdx].notebook_title = listName;
          }
        } else {
          cfg.synced_lists.push({
            provider: prov,
            external_list_id: listId,
            external_list_name: listName,
            enabled: true,
            target_mode: val,
            notebook_title: listName,
            folder_name: "",
            notebook_doc_id: "",
            options: {},
          });
        }
      }
      renderProjectsTablePanel();
    });

    const titleInput = tr.querySelector(".ts-row-title-input");
    titleInput?.addEventListener("input", (ev) => {
      const entry = (cfg.synced_lists || []).find((x) => x.provider === prov && x.external_list_id === listId);
      if (entry) entry.notebook_title = ev.target.value;
    });
  });
}

function syncDefaultRoutingListOptions() {
  const cfg = taskSyncState.config;
  const provSel = document.getElementById("ts-default-provider");
  const listSel = document.getElementById("ts-default-list");
  if (!cfg || !provSel || !listSel) return;

  const prov = provSel.value || "todoist";
  const savedTarget = cfg.handwritten_routing?.default_target;
  const currentVal = (savedTarget && savedTarget.provider === prov) ? savedTarget.external_list_id : listSel.value;
  const cached = taskSyncState.listsCache[prov];

  if (Array.isArray(cached) && cached.length > 0) {
    listSel.innerHTML = cached.map((item) =>
      `<option value="${escapeHtml(item.id)}" data-name="${escapeHtml(item.name)}">${escapeHtml(item.name)}${item.metadata?.is_inbox ? " (Inbox)" : ""}</option>`
    ).join("");
    if (currentVal && cached.some((x) => x.id === currentVal)) {
      listSel.value = currentVal;
    } else {
      const inbox = cached.find((x) => x.metadata?.is_inbox || x.name.toLowerCase() === "inbox");
      if (inbox) listSel.value = inbox.id;
    }
  } else if (savedTarget && savedTarget.provider === prov && savedTarget.external_list_id) {
    listSel.innerHTML = `<option value="${escapeHtml(savedTarget.external_list_id)}" data-name="${escapeHtml(savedTarget.external_list_name || savedTarget.external_list_id)}">${escapeHtml(savedTarget.external_list_name || savedTarget.external_list_id)}</option>`;
    listSel.value = savedTarget.external_list_id;
  } else if (!cfg.providers?.[prov]?.connected) {
    listSel.innerHTML = `<option value="">Connect ${escapeHtml(TS_PROVIDER_LABELS[prov] || prov)} first...</option>`;
  } else {
    listSel.innerHTML = `<option value="">Click ↻ to load lists...</option>`;
  }
}

function renderRoutingOverridesContainer() {
  const box = document.getElementById("ts-overrides-container");
  if (!box || !taskSyncState.config) return;
  const overrides = taskSyncState.config.handwritten_routing?.overrides || [];
  if (!overrides.length) {
    box.innerHTML = `<p class="form-hint">No per-notebook or folder overrides configured.</p>`;
    return;
  }
  box.innerHTML = overrides.map((ov, idx) => `
    <div class="ts-item-row" data-ov-idx="${idx}">
      <div class="ts-item-main">
        <span class="ts-status-pill">${ov.target_type === "folder" ? "Folder" : "Notebook"}</span>
        <strong>${escapeHtml(ov.doc_name || ov.doc_id)}</strong>
        <span style="color: var(--text-muted);">→</span>
        <span class="ts-provider-badge ${escapeHtml(ov.provider)}">${escapeHtml(TS_PROVIDER_LABELS[ov.provider] || ov.provider)}</span>
        <span>${escapeHtml(ov.external_list_name || ov.external_list_id)}</span>
      </div>
      <button type="button" class="btn btn-sm ts-ov-remove" title="Remove rule">✕</button>
    </div>
  `).join("");

  box.querySelectorAll(".ts-ov-remove").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      const idx = Number(ev.target.closest(".ts-item-row").dataset.ovIdx);
      taskSyncState.config.handwritten_routing.overrides.splice(idx, 1);
      renderRoutingOverridesContainer();
    });
  });
}

async function fetchRemoteListsForSelect(provider, selectEl, preserveVal = "") {
  if (!provider || !selectEl) return;
  const data = await ensureProviderListsLoaded(provider, true);
  if (!data.length) {
    selectEl.innerHTML = `<option value="">No lists found</option>`;
    return;
  }
  selectEl.innerHTML = data.map((item) =>
    `<option value="${escapeHtml(item.id)}" data-name="${escapeHtml(item.name)}">${escapeHtml(item.name)}</option>`
  ).join("");
  if (preserveVal && data.some((x) => x.id === preserveVal)) {
    selectEl.value = preserveVal;
  }
}

async function saveTaskSyncProvider(provider, payload, successMsg) {
  try {
    const res = await fetch(`/api/task-sync/providers/${encodeURIComponent(provider)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    taskSyncState.config = data;
    taskSyncState.listsCache[provider] = null;
    if (data.providers?.[provider]?.connected) {
      taskSyncState.activeProviderTab = provider;
    }
    renderTaskSyncUI(data);
    showToast(successMsg || "Provider settings saved", "success");
    if (data.providers?.[provider]?.connected) {
      await ensureProviderListsLoaded(provider, true);
    }
  } catch (err) {
    showToast(`Failed saving ${provider}: ${err.message}`, "error");
  }
}

async function testTaskSyncProvider(provider) {
  try {
    const res = await fetch(`/api/task-sync/providers/${encodeURIComponent(provider)}/test`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    showToast(`${TS_PROVIDER_LABELS[provider] || provider} connected (${data.list_count ?? 0} list(s) accessible)`, "success");
  } catch (err) {
    showToast(`${TS_PROVIDER_LABELS[provider] || provider} test failed: ${err.message}`, "error");
  }
}

async function saveTaskSyncConfig(andSync = false, btnEl = null) {
  if (!taskSyncState.config) return false;
  const defProv = document.getElementById("ts-default-provider")?.value || "";
  const defListSel = document.getElementById("ts-default-list");
  const defListId = defListSel?.value || "";
  const defListName = defListSel?.selectedOptions?.[0]?.dataset?.name || defListSel?.selectedOptions?.[0]?.textContent || defListId;

  const p = taskSyncState.config.providers || {};
  const providerFolders = {};
  for (const k of ["todoist", "google_tasks", "notion"]) {
    if (p[k]) {
      providerFolders[k] = {
        use_folder: !!p[k].use_folder,
        folder_name: (p[k].folder_name || TS_DEFAULT_FOLDERS[k]).trim(),
      };
    }
  }

  const payload = {
    enabled: !!document.getElementById("ts-enabled")?.checked,
    sync_interval_minutes: Number(document.getElementById("ts-interval")?.value || 5),
    synced_lists: taskSyncState.config.synced_lists || [],
    provider_folders: providerFolders,
    handwritten_routing: {
      enabled: !!document.getElementById("ts-routing-enabled")?.checked,
      push_captured: !!document.getElementById("ts-routing-push-captured")?.checked,
      push_typed: !!document.getElementById("ts-routing-push-typed")?.checked,
      default_target: (defProv && defListId)
        ? { provider: defProv, external_list_id: defListId, external_list_name: defListName, options: {} }
        : null,
      overrides: taskSyncState.config.handwritten_routing?.overrides || [],
    },
  };
  try {
    const res = await fetch("/api/task-sync/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    taskSyncState.config = data;
    renderTaskSyncUI(data);
    if (andSync) {
      await triggerExternalTaskSync(btnEl);
    } else {
      showToast("Task sync settings saved!", "success");
    }
    return true;
  } catch (err) {
    showToast(`Failed saving task sync settings: ${err.message}`, "error");
    return false;
  }
}

async function triggerExternalTaskSync(btnEl) {
  if (btnEl === externalSyncButton) busyTaskButtons.add(btnEl);
  const orig = btnEl ? btnEl.innerHTML : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "Syncing...";
  }
  try {
    const res = await fetch("/api/task-sync/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_notebooks: false }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    const added = (data.pulled || []).reduce((acc, r) => acc + (r.added || 0), 0);
    const pushed = data.pushed || 0;
    const nbCount = (data.notebooks?.updated_notebooks || []).length;
    const msg = `Task sync complete: ${pushed} pushed, ${added} new imported, ${nbCount} notebook(s) updated.`;
    showToast(data.errors?.length ? `${msg} (${data.errors.length} warning(s))` : msg, data.errors?.length ? "info" : "success");
    await fetchTasks();
    if (state.currentView === "settings") await loadTaskSyncSettings();
  } catch (err) {
    showToast(`External task sync failed: ${err.message}`, "error");
  } finally {
    if (btnEl) {
      busyTaskButtons.delete(btnEl);
      btnEl.disabled = btnEl === externalSyncButton && !taskEngineEnabled;
      btnEl.innerHTML = orig;
    }
  }
}

// Wire provider credential buttons
document.getElementById("btn-ts-todoist-save")?.addEventListener("click", () => {
  saveTaskSyncProvider("todoist", {
    enabled: document.getElementById("ts-todoist-enabled")?.checked,
    api_token: document.getElementById("ts-todoist-token")?.value || "",
  }, "Todoist settings saved");
});
document.getElementById("btn-ts-todoist-test")?.addEventListener("click", () => testTaskSyncProvider("todoist"));
document.getElementById("btn-ts-todoist-clear")?.addEventListener("click", () => {
  if (!confirm("Disconnect Todoist and remove stored API token?")) return;
  saveTaskSyncProvider("todoist", { clear_credentials: true }, "Todoist disconnected");
});

document.getElementById("btn-ts-notion-save")?.addEventListener("click", () => {
  saveTaskSyncProvider("notion", {
    enabled: document.getElementById("ts-notion-enabled")?.checked,
    api_token: document.getElementById("ts-notion-token")?.value || "",
  }, "Notion settings saved");
});
document.getElementById("btn-ts-notion-test")?.addEventListener("click", () => testTaskSyncProvider("notion"));
document.getElementById("btn-ts-notion-clear")?.addEventListener("click", () => {
  if (!confirm("Disconnect Notion and remove stored token?")) return;
  saveTaskSyncProvider("notion", { clear_credentials: true }, "Notion disconnected");
});

document.getElementById("btn-ts-google-save")?.addEventListener("click", () => {
  saveTaskSyncProvider("google_tasks", {
    enabled: document.getElementById("ts-google-enabled")?.checked,
    client_id: document.getElementById("ts-google-client-id")?.value || "",
    client_secret: document.getElementById("ts-google-client-secret")?.value || "",
    redirect_uri: document.getElementById("ts-google-redirect-uri")?.value || "",
  }, "Google OAuth credentials saved");
});
document.getElementById("btn-ts-google-connect")?.addEventListener("click", async () => {
  try {
    await fetch("/api/task-sync/providers/google_tasks", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        client_id: document.getElementById("ts-google-client-id")?.value || "",
        client_secret: document.getElementById("ts-google-client-secret")?.value || "",
        redirect_uri: document.getElementById("ts-google-redirect-uri")?.value || "",
      }),
    });
    const redirectUri = document.getElementById("ts-google-redirect-uri")?.value || "";
    const res = await fetch("/api/task-sync/google/auth-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ redirect_uri: redirectUri }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    window.location.href = data.auth_url;
  } catch (err) {
    showToast(`Google OAuth error: ${err.message}`, "error");
  }
});
document.getElementById("btn-ts-google-exchange")?.addEventListener("click", async () => {
  const code = document.getElementById("ts-google-manual-code")?.value || "";
  const redirectUri = document.getElementById("ts-google-redirect-uri")?.value || "";
  if (!code.trim()) return showToast("Paste the authorization code or callback URL first", "error");
  try {
    const res = await fetch("/api/task-sync/google/exchange-code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, redirect_uri: redirectUri }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    taskSyncState.config = data;
    taskSyncState.activeProviderTab = "google_tasks";
    renderTaskSyncUI(data);
    document.getElementById("ts-google-manual-code").value = "";
    showToast("Google Tasks connected!", "success");
    await ensureProviderListsLoaded("google_tasks", true);
  } catch (err) {
    showToast(`Code exchange failed: ${err.message}`, "error");
  }
});
document.getElementById("btn-ts-google-test")?.addEventListener("click", () => testTaskSyncProvider("google_tasks"));
document.getElementById("btn-ts-google-clear")?.addEventListener("click", () => {
  if (!confirm("Disconnect Google Tasks?")) return;
  saveTaskSyncProvider("google_tasks", { clear_credentials: true }, "Google Tasks disconnected");
});

// Project table provider tabs + single folder toggle + refresh
document.querySelectorAll("#ts-projects-tabs .ts-provider-tab").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const prov = btn.dataset.provider;
    if (!prov) return;
    taskSyncState.activeProviderTab = prov;
    renderProjectsTablePanel();
    await ensureProviderListsLoaded(prov, false);
  });
});

document.getElementById("ts-provider-use-folder")?.addEventListener("change", (ev) => {
  const prov = taskSyncState.activeProviderTab;
  if (!taskSyncState.config?.providers?.[prov]) return;
  taskSyncState.config.providers[prov].use_folder = ev.target.checked;
  const folderInput = document.getElementById("ts-provider-folder-name");
  if (folderInput) folderInput.style.display = ev.target.checked ? "" : "none";
});

document.getElementById("ts-provider-folder-name")?.addEventListener("input", (ev) => {
  const prov = taskSyncState.activeProviderTab;
  if (!taskSyncState.config?.providers?.[prov]) return;
  taskSyncState.config.providers[prov].folder_name = ev.target.value;
});

document.getElementById("btn-ts-refresh-projects")?.addEventListener("click", () => {
  ensureProviderListsLoaded(taskSyncState.activeProviderTab, true);
});

// Consolidated task list sync toggle & target selectors
document.getElementById("ts-routing-enabled")?.addEventListener("change", async (ev) => {
  const enabled = ev.target.checked;
  document.getElementById("ts-routing-body")?.classList.toggle("ts-routing-dimmed", !enabled);
  if (enabled) {
    const prov = document.getElementById("ts-default-provider")?.value || "todoist";
    await ensureProviderListsLoaded(prov, false);
    syncDefaultRoutingListOptions();
  }
});

document.getElementById("ts-default-provider")?.addEventListener("change", async (ev) => {
  const prov = ev.target.value;
  syncDefaultRoutingListOptions();
  await ensureProviderListsLoaded(prov, false);
  syncDefaultRoutingListOptions();
});

document.getElementById("btn-ts-default-load")?.addEventListener("click", async () => {
  const prov = document.getElementById("ts-default-provider")?.value;
  if (!prov) return;
  await ensureProviderListsLoaded(prov, true);
  syncDefaultRoutingListOptions();
});

// Advanced overrides
document.getElementById("ts-ov-target-type")?.addEventListener("change", populateOverrideTargetOptions);
document.getElementById("btn-ts-ov-load")?.addEventListener("click", () => {
  const provider = document.getElementById("ts-ov-provider")?.value;
  fetchRemoteListsForSelect(provider, document.getElementById("ts-ov-list"));
});
document.getElementById("btn-ts-add-override")?.addEventListener("click", () => {
  if (!taskSyncState.config) return;
  const targetType = document.getElementById("ts-ov-target-type")?.value || "document";
  const docSel = document.getElementById("ts-ov-doc-select");
  const docId = docSel?.value || "";
  const docName = docSel?.selectedOptions?.[0]?.dataset?.name || docSel?.selectedOptions?.[0]?.textContent || docId;
  const provider = document.getElementById("ts-ov-provider")?.value;
  const listSel = document.getElementById("ts-ov-list");
  const listId = listSel?.value || "";
  const listName = listSel?.selectedOptions?.[0]?.dataset?.name || listSel?.selectedOptions?.[0]?.textContent || listId;
  if (!docId || !provider || !listId) return showToast("Select a notebook/folder and a destination list first", "error");

  taskSyncState.config.handwritten_routing = taskSyncState.config.handwritten_routing || { enabled: false, overrides: [] };
  taskSyncState.config.handwritten_routing.overrides = (taskSyncState.config.handwritten_routing.overrides || []).filter(
    (o) => !(o.target_type === targetType && o.doc_id === docId)
  );
  taskSyncState.config.handwritten_routing.overrides.push({
    target_type: targetType,
    doc_id: docId,
    doc_name: docName,
    provider,
    external_list_id: listId,
    external_list_name: listName,
    options: {},
  });
  renderRoutingOverridesContainer();
});

// Save & Sync buttons
document.getElementById("btn-ts-save")?.addEventListener("click", () => saveTaskSyncConfig(false));
document.getElementById("btn-ts-save-and-sync")?.addEventListener("click", (ev) => saveTaskSyncConfig(true, ev.currentTarget));
document.getElementById("btn-ts-sync-now")?.addEventListener("click", (ev) => triggerExternalTaskSync(ev.currentTarget));
document.getElementById("btn-tasks-sync-external")?.addEventListener("click", (ev) => triggerExternalTaskSync(ev.currentTarget));
document.getElementById("btn-tasks-open-sync-settings")?.addEventListener("click", () => {
  navigateToView("settings");
  setTimeout(() => document.getElementById("settings-task-sync")?.scrollIntoView({ behavior: "smooth" }), 80);
});

// Load initial task sync config quietly so Tasks modal knows routing state
loadTaskSyncSettings();

// --- Experimental Mac App UI ("Column Rules" — Un-remarkable for Mac v0.36) ---
const macUiState = {
  enabled: localStorage.getItem("rmc_mac_ui") === "1",
  showToday: localStorage.getItem("rmc_mac_show_today") !== "0",
  showTablet: localStorage.getItem("rmc_mac_show_tablet") !== "0",
  lastContinueBooks: [],
  lastStatus: null,
  clockTimer: null,
};

function isMacUiEnabled() {
  return macUiState.enabled;
}

function updateMacColumnCollapseClasses() {
  const ws = document.getElementById("mac-workspace");
  const colToday = document.getElementById("mac-col-today");
  const colTablet = document.getElementById("mac-col-tablet");
  if (!ws) return;
  ws.classList.toggle("today-collapsed", !macUiState.showToday);
  ws.classList.toggle("tablet-collapsed", !macUiState.showTablet);
  if (colToday) colToday.classList.toggle("is-collapsed", !macUiState.showToday);
  if (colTablet) colTablet.classList.toggle("is-collapsed", !macUiState.showTablet);
}

function updateMacSectionTabActive(activeTab) {
  document.querySelectorAll("#mac-section-tabs .mac-section-tab").forEach((btn) => {
    const active = btn.dataset.macTab === activeTab;
    btn.classList.toggle("active", active);
    if (active) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });
}

function applyMacUiMode(enabled, persist = true) {
  macUiState.enabled = !!enabled;
  if (persist) {
    try { localStorage.setItem("rmc_mac_ui", enabled ? "1" : "0"); } catch (_) {}
  }
  if (enabled) {
    document.documentElement.setAttribute("data-ui", "mac");
    if (el.searchInput) el.searchInput.placeholder = "search everything, handwriting too";
  } else {
    document.documentElement.removeAttribute("data-ui");
    if (el.searchInput) el.searchInput.placeholder = "Search library... (Cmd+K)";
  }
  applyAccentColor(state.accentPreset, state.customAccentHex, false);
  const toggle = document.getElementById("toggle-experimental-mac-ui");
  if (toggle) toggle.checked = !!enabled;
  updateMacColumnCollapseClasses();

  if (enabled) {
    renderMacWorkspace();
    if (!macUiState.clockTimer) {
      macUiState.clockTimer = setInterval(() => {
        if (macUiState.enabled) {
          renderMacTodayBand();
          renderMacTabletBand();
        }
      }, 60000);
    }
  } else if (macUiState.clockTimer) {
    clearInterval(macUiState.clockTimer);
    macUiState.clockTimer = null;
  }
}

function _formatMacTime() {
  const now = new Date();
  return now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

function _formatMacDate() {
  return new Date().toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" }).toLowerCase();
}

function _formatRelativeAge(tsSeconds) {
  if (!tsSeconds) return "never";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - tsSeconds));
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

async function renderMacPickUpBand() {
  const band = document.getElementById("mac-pickup-band");
  if (!band) return;
  if (!isMacUiEnabled()) {
    band.hidden = true;
    return;
  }
  const onHome = state.currentFolder === "" && (!state.currentFilter || state.currentFilter === "all") && !el.searchInput?.value.trim();
  if (!onHome) {
    band.hidden = true;
    return;
  }
  let books = macUiState.lastContinueBooks;
  try {
    const res = await fetch("/api/documents/continue-reading?limit=4");
    if (res.ok) {
      books = (await res.json()).documents || [];
      macUiState.lastContinueBooks = books;
    }
  } catch (_) {}

  const top = books[0];
  if (!top) {
    band.hidden = true;
    return;
  }

  const isNotebook = top.file_type === "notebook";
  const total = Math.max(top.page_count || 1, 1);
  const page = Math.min((top.last_opened_page || 0) + 1, total);
  const pct = Math.round((page / total) * 100);
  const isDark = state.appTheme === "dark";
  const thumbUrl = `/api/documents/${encodeURIComponent(top.id)}/thumbnail?h=${encodeURIComponent(top.doc_hash || "")}&dark=${isDark}&v=5`;
  const heading = isNotebook ? "continue writing" : "continue reading";
  const detail = isNotebook ? `${total} pages` : `page ${page} of ${total} · ${pct}%`;

  band.hidden = false;
  band.innerHTML = `
    <div class="mac-pickup-heading">${heading}</div>
    <div class="mac-pickup-body">
      <div class="mac-pickup-cover" data-open-doc="${escapeHtml(top.id)}">
        <img src="${thumbUrl}" alt="">
      </div>
      <div class="mac-pickup-info">
        <h2 class="mac-pickup-title" data-open-doc="${escapeHtml(top.id)}">${escapeHtml(top.visible_name)}</h2>
        <div class="mac-pickup-meta">${escapeHtml(detail)}</div>
        ${isNotebook ? "" : `<div class="mac-progress-line"><span style="width:${Math.max(2, pct)}%"></span></div>`}
        <button type="button" class="mac-pickup-cta" data-open-doc="${escapeHtml(top.id)}">continue</button>
      </div>
    </div>
  `;
  band.querySelectorAll("[data-open-doc]").forEach((node) => {
    node.addEventListener("click", () => openReader(top.id));
  });
}

function renderMacTodayBand(openCount = null, recentCount = null) {
  const elBand = document.getElementById("mac-today-band");
  if (!elBand) return;
  const openTasks = openCount !== null ? openCount : Number(document.getElementById("mac-tab-tasks-count")?.textContent || 0);
  const recent = recentCount !== null ? recentCount : Math.min((state.allDocs || []).filter((d) => d.type !== "CollectionType").length, 8);
  elBand.innerHTML = `
    <div class="mac-band-clock">${escapeHtml(_formatMacTime())}</div>
    <div class="mac-band-facts">
      <div class="mac-band-fact">${escapeHtml(_formatMacDate())}</div>
      <div class="mac-band-fact"><strong>${openTasks}</strong> open task${openTasks === 1 ? "" : "s"}</div>
      <div class="mac-band-fact"><strong>${recent}</strong> recent item${recent === 1 ? "" : "s"}</div>
    </div>
  `;
}

async function renderMacTodayColumn(openTasks) {
  if (!isMacUiEnabled()) return;
  if (taskEngineEnabled === null) taskEngineRequest("GET");
  const tasksBox = document.getElementById("mac-today-tasks");
  const tasksHeading = document.getElementById("mac-today-tasks-heading");
  const changedBox = document.getElementById("mac-today-changed");

  if (!openTasks) {
    openTasks = [];
    try {
      const res = await fetch("/api/tasks?status=open");
      if (res.ok) openTasks = await res.json();
    } catch (_) {}
  }

  if (tasksHeading) tasksHeading.textContent = `open tasks · ${openTasks.length}`;
  if (tasksBox) {
    if (!openTasks.length) {
      tasksBox.innerHTML = `<div class="mac-ruled-empty">all clear</div>`;
    } else {
      tasksBox.innerHTML = openTasks.slice(0, 8).map((t) => `
        <div class="mac-ruled-row" data-mac-task-id="${escapeHtml(t.id)}" data-mac-task-doc="${escapeHtml(t.doc_id || "")}" data-mac-task-page="${Number(t.page_idx || 0)}">
          <button type="button" class="mac-task-check" title="Mark complete" aria-label="Complete ${escapeHtml(t.clean_text || t.raw_text)}" ${!taskEngineEnabled || busyTaskIds.has(String(t.id)) ? "disabled" : ""}></button>
          <span class="mac-ruled-row-title">${escapeHtml(t.clean_text || t.raw_text)}</span>
        </div>
      `).join("");
      tasksBox.querySelectorAll(".mac-ruled-row").forEach((row) => {
        const tid = row.dataset.macTaskId;
        row.querySelector(".mac-task-check")?.addEventListener("click", async (ev) => {
          ev.stopPropagation();
          if (!taskEngineEnabled || busyTaskIds.has(tid)) return;
          const button = ev.currentTarget;
          busyTaskIds.add(tid);
          button.disabled = true;
          try {
            await taskRequest(`/api/tasks/${encodeURIComponent(tid)}/status`, "POST", { status: "completed" });
          } catch (err) {
            showToast(`Could not update task: ${err.message}`, "error");
          } finally {
            busyTaskIds.delete(tid);
            button.disabled = !taskEngineEnabled;
            await fetchTasks();
          }
        });
        row.addEventListener("click", () => {
          const did = row.dataset.macTaskDoc;
          if (did) openReader(did, Number(row.dataset.macTaskPage || 0));
          else openTasksPage();
        });
      });
    }
  }

  // Recently modified items
  const allDocs = (state.allDocs && state.allDocs.length ? state.allDocs : state.currentRenderedDocs || [])
    .filter((d) => d.type !== "CollectionType" && !d.deleted)
    .slice()
    .sort((a, b) => String(b.last_modified || "").localeCompare(String(a.last_modified || "")));

  const todayStart = new Date();
  todayStart.setHours(0, 0, 0, 0);
  const changedToday = allDocs.filter((d) => Number(d.last_modified || 0) >= todayStart.getTime());
  const recentList = (changedToday.length ? changedToday : allDocs).slice(0, 8);

  renderMacTodayBand(openTasks.length, changedToday.length || recentList.length);

  if (changedBox) {
    if (!recentList.length) {
      changedBox.innerHTML = `<div class="mac-ruled-empty">nothing yet</div>`;
    } else {
      changedBox.innerHTML = recentList.map((d) => `
        <button type="button" class="mac-ruled-row" data-mac-open-doc="${escapeHtml(d.id)}">
          <span class="mac-ruled-row-title">${escapeHtml(d.visible_name)}</span>
          <span class="mac-ruled-row-count">${escapeHtml((d.file_type || "note").toLowerCase())}</span>
        </button>
      `).join("");
      changedBox.querySelectorAll("[data-mac-open-doc]").forEach((btn) => {
        btn.addEventListener("click", () => openReader(btn.dataset.macOpenDoc));
      });
    }
  }
}

async function renderMacTabletBand() {
  const band = document.getElementById("mac-tablet-band");
  if (!band) return;
  let syncInfo = macUiState.lastStatus;
  try {
    const res = await fetch("/api/status");
    if (res.ok) {
      const data = await res.json();
      syncInfo = data.sync || data;
      macUiState.lastStatus = syncInfo;
    }
  } catch (_) {}

  const docs = state.allDocs && state.allDocs.length ? state.allDocs : (state.currentRenderedDocs || []);
  const folderCount = docs.filter((d) => d.type === "CollectionType").length;
  const itemCount = docs.filter((d) => d.type !== "CollectionType").length;
  const syncState = syncInfo?.demo_mode
    ? "demo mode · sample data"
    : syncInfo?.is_authenticated
      ? (syncInfo?.status === "syncing" ? "syncing..." : `synced · ${_formatRelativeAge(syncInfo?.last_sync_time)}`)
      : "not connected";

  band.innerHTML = `
    <div class="mac-band-facts">
      <div class="mac-band-fact"><strong>${escapeHtml(syncState)}</strong></div>
      <div class="mac-band-fact">${itemCount} items · ${folderCount} folders</div>
      <div class="mac-band-fact">${escapeHtml(_formatMacTime())} · ${escapeHtml(_formatMacDate())}</div>
    </div>
    <button type="button" class="mac-band-link" id="mac-tablet-sync-now">sync now</button>
  `;
  document.getElementById("mac-tablet-sync-now")?.addEventListener("click", async () => {
    try {
      await fetch("/api/sync/trigger", { method: "POST" });
      showToast("Cloud sync triggered", "info");
      setTimeout(() => renderMacTabletBand(), 1200);
    } catch (_) {}
  });
}

async function renderMacTabletColumn() {
  if (!isMacUiEnabled()) return;
  await renderMacTabletBand();

  const foldersBox = document.getElementById("mac-tablet-folders");
  const kindsBox = document.getElementById("mac-tablet-kinds");
  const moreBox = document.getElementById("mac-tablet-more");

  let allDocs = state.allDocs || [];
  if (!allDocs.length) {
    try {
      const res = await fetch("/api/documents");
      if (res.ok) {
        allDocs = await res.json();
        state.allDocs = allDocs;
      }
    } catch (_) {}
  }

  const rootFolders = allDocs
    .filter((d) => d.type === "CollectionType" && !d.deleted && (d.parent_id || "") === "")
    .sort((a, b) => (a.visible_name || "").localeCompare(b.visible_name || ""));

  if (foldersBox) {
    if (!rootFolders.length) {
      foldersBox.innerHTML = `<div class="mac-ruled-empty">no folders</div>`;
    } else {
      foldersBox.innerHTML = rootFolders.slice(0, 10).map((f) => `
        <button type="button" class="mac-ruled-row" data-mac-folder-id="${escapeHtml(f.id)}">
          <span class="mac-ruled-row-title">${escapeHtml(f.visible_name)}</span>
          <span class="mac-ruled-row-count">→</span>
        </button>
      `).join("");
      foldersBox.querySelectorAll("[data-mac-folder-id]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.currentFolder = btn.dataset.macFolderId;
          if (typeof updateBreadcrumbs === "function") updateBreadcrumbs();
          fetchDocuments();
        });
      });
    }
  }

  const nonFolders = allDocs.filter((d) => d.type !== "CollectionType" && !d.deleted);
  const countType = (ft) => nonFolders.filter((d) => d.file_type === ft).length;
  const kinds = [
    { key: "notebook", label: "notebooks", count: countType("notebook") },
    { key: "pdf", label: "pdfs", count: countType("pdf") },
    { key: "epub", label: "epubs", count: countType("epub") },
  ];

  if (kindsBox) {
    kindsBox.innerHTML = kinds.map((k) => `
      <button type="button" class="mac-ruled-row" data-mac-kind="${k.key}">
        <span class="mac-ruled-row-title">${k.label}</span>
        <span class="mac-ruled-row-count">${k.count}</span>
      </button>
    `).join("");
    kindsBox.querySelectorAll("[data-mac-kind]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.currentFolder = "";
        state.currentFilter = btn.dataset.macKind;
        document.querySelectorAll(".filter-tab").forEach((t) => {
          t.classList.toggle("active", t.dataset.type === state.currentFilter);
        });
        fetchDocuments();
      });
    });
  }

  if (moreBox) {
    moreBox.innerHTML = `
      <button type="button" class="mac-ruled-row" data-mac-more="all"><span class="mac-ruled-row-title">all library</span><span class="mac-ruled-row-count">${nonFolders.length}</span></button>
      <button type="button" class="mac-ruled-row" data-mac-more="tasks"><span class="mac-ruled-row-title">tasks</span><span class="mac-ruled-row-count">→</span></button>
      <button type="button" class="mac-ruled-row" data-mac-more="highlights"><span class="mac-ruled-row-title">highlights</span><span class="mac-ruled-row-count">→</span></button>
      <button type="button" class="mac-ruled-row" data-mac-more="settings"><span class="mac-ruled-row-title">settings</span><span class="mac-ruled-row-count">→</span></button>
    `;
    moreBox.querySelectorAll("[data-mac-more]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const action = btn.dataset.macMore;
        if (action === "all") {
          state.currentFolder = "";
          state.currentFilter = "";
          document.querySelectorAll(".filter-tab").forEach((t) => t.classList.toggle("active", t.dataset.type === ""));
          fetchDocuments();
        } else if (action === "tasks") {
          openTasksPage();
        } else if (action === "highlights") {
          openHighlightsModal();
        } else if (action === "settings") {
          navigateToView("settings");
        }
      });
    });
  }
}

function renderMacWorkspace() {
  if (!isMacUiEnabled()) return;
  const cnt = document.getElementById("mac-library-count");
  if (cnt) {
    const n = (state.currentRenderedDocs || []).length;
    cnt.textContent = `${n}`;
  }
  renderMacPickUpBand();
  renderMacTodayColumn();
  renderMacTabletColumn();
}

// Wire Accent Colour Picker swatches & custom colour input
document.querySelectorAll("#accent-swatch-grid button[data-accent-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const preset = btn.getAttribute("data-accent-preset") || "default";
    applyAccentColor(preset, state.customAccentHex, true);
  });
});

const accentCustomInputEl = document.getElementById("accent-custom-input");
if (accentCustomInputEl) {
  const onCustomPick = (ev) => {
    applyAccentColor("custom", ev.target.value, true);
  };
  accentCustomInputEl.addEventListener("input", onCustomPick);
  accentCustomInputEl.addEventListener("change", onCustomPick);
}

// Wire Experimental UI toggle + collapsible rails + top section tabs
document.getElementById("toggle-experimental-mac-ui")?.addEventListener("change", (ev) => {
  applyMacUiMode(ev.target.checked, true);
  showToast(ev.target.checked ? "Experimental UI enabled" : "Switched back to standard UI", "success");
});

document.querySelectorAll("[data-mac-collapse]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const which = btn.dataset.macCollapse;
    if (which === "today") {
      macUiState.showToday = false;
      localStorage.setItem("rmc_mac_show_today", "0");
    } else if (which === "tablet") {
      macUiState.showTablet = false;
      localStorage.setItem("rmc_mac_show_tablet", "0");
    }
    updateMacColumnCollapseClasses();
  });
});

document.querySelectorAll("[data-mac-expand]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const which = btn.dataset.macExpand;
    if (which === "today") {
      macUiState.showToday = true;
      localStorage.setItem("rmc_mac_show_today", "1");
    } else if (which === "tablet") {
      macUiState.showTablet = true;
      localStorage.setItem("rmc_mac_show_tablet", "1");
    }
    updateMacColumnCollapseClasses();
  });
});

document.getElementById("mac-today-tasks-all")?.addEventListener("click", openTasksPage);
document.getElementById("mac-tablet-folders-all")?.addEventListener("click", () => {
  state.currentFolder = "";
  state.currentFilter = "folder";
  document.querySelectorAll(".filter-tab").forEach((t) => t.classList.toggle("active", t.dataset.type === "folder"));
  fetchDocuments();
});

document.querySelectorAll("#mac-section-tabs .mac-section-tab").forEach((btn) => {
  btn.addEventListener("click", (event) => {
    const tab = btn.dataset.macTab;
    if (btn.matches("a")) {
      if (!isPlainLinkClick(event)) return;
      event.preventDefault();
    }
    if (tab === "highlights") {
      closeAskModal(false);
      closeMeetingsModal(false);
      openHighlightsModal();
      updateMacSectionTabActive(tab);
    } else if (tab === "ask") {
      document.getElementById("highlights-modal").style.display = "none";
      closeMeetingsModal(false);
      openAskModal();
      updateMacSectionTabActive(tab);
    } else if (tab === "meetings") {
      document.getElementById("highlights-modal").style.display = "none";
      closeAskModal(false);
      openMeetingsModal();
      updateMacSectionTabActive(tab);
    } else {
      document.getElementById("highlights-modal").style.display = "none";
      closeAskModal(false);
      closeMeetingsModal(false);
      navigateToView(tab);
    }
  });
});

// Initialize Mac UI state on startup
applyMacUiMode(macUiState.enabled, false);

// --- Demo Mode (Reversible Sample Data) ---
let demoModeBusy = false;

function updateDemoModeUi(enabled, stats = null) {
  const pill = document.getElementById("demo-mode-header-pill");
  const toggle = document.getElementById("toggle-demo-mode");
  const toggleLabel = document.getElementById("toggle-demo-mode-label");
  const badge = document.getElementById("demo-mode-active-badge");
  const actions = document.getElementById("demo-mode-actions");
  const card = document.getElementById("demo-mode-card");
  const summary = document.getElementById("demo-mode-summary");

  if (pill) pill.style.display = enabled ? "inline-flex" : "none";
  if (toggle && !demoModeBusy) toggle.checked = Boolean(enabled);
  if (toggleLabel) toggleLabel.textContent = enabled ? "Enabled" : "Enable";
  if (badge) badge.style.display = enabled ? "inline-flex" : "none";
  if (actions) actions.style.display = enabled ? "flex" : "none";
  if (card) card.classList.toggle("demo-mode-card-active", Boolean(enabled));

  if (summary) {
    if (enabled && stats && typeof stats.documents === "number") {
      summary.textContent =
        `Showing ${stats.documents} sample items across ${stats.folders} folders (${stats.notebooks} notebooks, ${stats.pdfs} PDFs, ${stats.epubs} EPUBs, ${stats.tasks} tasks). ` +
        `Real data, credentials, and cloud sync remain paused — turn this off anytime to restore your library.`;
    } else if (enabled) {
      summary.textContent =
        "Showing isolated sample data for demos. Your real library, credentials, cloud sync, and external task providers are paused and untouched.";
    } else {
      summary.textContent =
        "Switches to an isolated sample workspace with books, sketches, annotated PDFs, highlights, and tasks. Your real library, credentials, cloud sync, and external task providers are paused and never modified.";
    }
  }
}

async function loadDemoModeStatus() {
  try {
    const res = await fetch("/api/demo");
    if (!res.ok) return;
    const data = await res.json();
    updateDemoModeUi(Boolean(data.enabled), data.stats || null);
  } catch (e) {
    console.debug("Failed to load demo mode status", e);
  }
}

async function setDemoMode(enabled, reset = false) {
  if (demoModeBusy) return;
  demoModeBusy = true;

  const toggle = document.getElementById("toggle-demo-mode");
  const btnReset = document.getElementById("btn-demo-reset");
  const btnExit = document.getElementById("btn-demo-exit");
  if (toggle) toggle.disabled = true;
  if (btnReset) btnReset.disabled = true;
  if (btnExit) btnExit.disabled = true;

  try {
    const res = await fetch("/api/demo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: Boolean(enabled), reset: Boolean(reset) }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    const data = await res.json();

    // Reset local in-memory views so no real/demo items mix across modes
    state.currentFolder = "";
    state.folderPath = [{ id: "", name: "Home" }];
    state.allDocs = [];
    state.currentRenderedDocs = [];
    highlightBooks = null;
    if (state.currentDoc && typeof closeReader === "function") {
      closeReader();
    }
    if (typeof renderBreadcrumbs === "function") renderBreadcrumbs();

    demoModeBusy = false;
    updateDemoModeUi(Boolean(data.enabled), data.stats || null);

    await Promise.all([
      fetchStatus(),
      fetchDocuments(),
      fetchTasks(),
      updateSettingsSystemStats(),
      loadTaskSyncSettings(),
      loadDeliverySettings(),
    ]);
    if (typeof renderMacWorkspace === "function") renderMacWorkspace();

    if (enabled && reset) {
      showToast("Demo data reset to fresh sample library", "success");
    } else if (enabled) {
      showToast("Demo Mode enabled — showing isolated sample data", "success");
    } else {
      showToast("Demo Mode disabled — real library restored", "success");
    }
  } catch (e) {
    console.error("Failed to toggle demo mode:", e);
    showToast(`Demo Mode update failed: ${e.message}`, "error");
    await loadDemoModeStatus();
  } finally {
    demoModeBusy = false;
    if (toggle) toggle.disabled = false;
    if (btnReset) btnReset.disabled = false;
    if (btnExit) btnExit.disabled = false;
  }
}

document.getElementById("toggle-demo-mode")?.addEventListener("change", (ev) => {
  setDemoMode(Boolean(ev.target.checked), false);
});

document.getElementById("btn-demo-reset")?.addEventListener("click", () => {
  setDemoMode(true, true);
});

document.getElementById("btn-demo-exit")?.addEventListener("click", () => {
  setDemoMode(false, false);
});

document.getElementById("demo-mode-header-pill")?.addEventListener("click", () => {
  navigateToView("settings", true);
  setTimeout(() => {
    document.getElementById("settings-demo")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, 60);
});

// --- Security Settings (Optional API Token) ---
let _securityState = { auth_required: false, source: "none" };

function renderSecuritySettings(data) {
  _securityState = {
    auth_required: Boolean(data && data.auth_required),
    source: (data && data.source) || "none",
  };
  if (el.securityTokenStatus) {
    if (_securityState.source === "environment") {
      el.securityTokenStatus.textContent = "Active — configured via RMC_API_TOKEN environment variable.";
    } else if (_securityState.source === "database") {
      el.securityTokenStatus.textContent = "Active — token saved in Settings. Clients need Authorization: Bearer <token>.";
    } else {
      el.securityTokenStatus.textContent = "No token set — open access on your local network.";
    }
  }
  if (el.btnSecurityGenerateToken) {
    el.btnSecurityGenerateToken.disabled = _securityState.source === "environment";
    el.btnSecurityGenerateToken.textContent = _securityState.auth_required ? "Regenerate Token" : "Generate Token";
  }
  if (el.btnSecurityClearToken) {
    el.btnSecurityClearToken.style.display = _securityState.source === "database" ? "inline-flex" : "none";
  }
}

async function loadSecuritySettings() {
  try {
    const res = await fetch("/api/settings/security");
    if (!res.ok) return;
    renderSecuritySettings(await res.json());
  } catch (e) {
    console.debug("Failed to load security settings", e);
  }
}

if (el.btnSecurityGenerateToken) {
  el.btnSecurityGenerateToken.addEventListener("click", async () => {
    if (_securityState.auth_required) {
      if (!confirm("Generate a new API token? Existing clients using the previous token will need to update it.")) {
        return;
      }
    }
    el.btnSecurityGenerateToken.disabled = true;
    try {
      const res = await fetch("/api/settings/security/token", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Failed to generate API token", "error");
        return;
      }
      renderSecuritySettings(data);
      if (el.securityTokenValue) el.securityTokenValue.textContent = data.token || "";
      if (el.securityTokenReveal) el.securityTokenReveal.style.display = "block";
      showToast("API token generated — copy it now", "success");
    } catch (e) {
      showToast("Failed to generate API token", "error");
    } finally {
      el.btnSecurityGenerateToken.disabled = _securityState.source === "environment";
    }
  });
}

if (el.btnSecurityCopyToken) {
  el.btnSecurityCopyToken.addEventListener("click", async () => {
    const val = el.securityTokenValue ? el.securityTokenValue.textContent : "";
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      showToast("API token copied to clipboard", "success");
    } catch (_) {
      showToast("Could not copy automatically — select the token text to copy", "info");
    }
  });
}

if (el.btnSecurityDismissToken) {
  el.btnSecurityDismissToken.addEventListener("click", () => {
    if (el.securityTokenValue) el.securityTokenValue.textContent = "";
    if (el.securityTokenReveal) el.securityTokenReveal.style.display = "none";
  });
}

if (el.btnSecurityClearToken) {
  el.btnSecurityClearToken.addEventListener("click", async () => {
    if (!confirm("Clear the API token? Anyone who can reach this server will have open access without a token.")) {
      return;
    }
    el.btnSecurityClearToken.disabled = true;
    try {
      const res = await fetch("/api/settings/security/token", { method: "DELETE" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Failed to clear API token", "error");
        return;
      }
      if (el.securityTokenValue) el.securityTokenValue.textContent = "";
      if (el.securityTokenReveal) el.securityTokenReveal.style.display = "none";
      renderSecuritySettings(data);
      showToast("API token cleared", "success");
    } catch (_) {
      showToast("Failed to clear API token", "error");
    } finally {
      el.btnSecurityClearToken.disabled = false;
    }
  });
}

// --- Initialization & Routing ---
setViewMode(state.viewMode);
fetchStatus();
if (!/^\/tasks\/?$/.test(location.pathname)) fetchTasks();
fetchDocuments();

// Surface Google OAuth callback result toast when returning to Settings
try {
  const oauthParams = new URLSearchParams(window.location.search);
  if (oauthParams.get("google_tasks") === "connected") {
    showToast("Google Tasks connected successfully!", "success");
  } else if (oauthParams.get("google_tasks_error")) {
    showToast(`Google Tasks connection failed: ${oauthParams.get("google_tasks_error")}`, "error");
  }
} catch (_) {}

function restoreViewFromLocation() {
  ++readerRequest;
  const url = new URL(location.href);
  const view = /^\/tasks\/?$/.test(url.pathname) ? "tasks" :
    (url.searchParams.get("view") === "settings" ? "settings" : "library");
  const docId = url.searchParams.get("read") || url.searchParams.get("doc");
  if (state.currentDoc && !docId) closeReader(false);
  navigateToView(view, false);
  if (docId && view !== "settings") {
    const page = url.searchParams.get("page");
    openReader(docId, page === null ? null : Number.parseInt(page, 10));
  }
}

window.addEventListener("popstate", restoreViewFromLocation);
restoreViewFromLocation();

// --- Ask your notes ---
function openAskModal() {
  const modal = document.getElementById("ask-modal");
  if (!modal) return;
  modal.style.display = "flex";
  document.getElementById("ask-input")?.focus();
}

function closeAskModal(restoreTab = true) {
  const modal = document.getElementById("ask-modal");
  if (modal) modal.style.display = "none";
  if (restoreTab && typeof updateMacSectionTabActive === "function") {
    updateMacSectionTabActive(state.currentView);
  }
}

async function submitAskQuestion(event) {
  event.preventDefault();
  const input = document.getElementById("ask-input");
  const submitBtn = document.getElementById("btn-ask-submit");
  const statusEl = document.getElementById("ask-status");
  const resultEl = document.getElementById("ask-result");
  const answerEl = document.getElementById("ask-answer");
  const sourcesWrap = document.getElementById("ask-sources-wrap");
  const sourcesEl = document.getElementById("ask-sources");
  const question = (input?.value || "").trim();
  if (!question || !statusEl || !resultEl || !answerEl || !sourcesWrap || !sourcesEl) return;

  if (submitBtn) submitBtn.disabled = true;
  statusEl.className = "ask-status";
  statusEl.textContent = "Searching notes and asking AI…";
  statusEl.style.display = "block";
  resultEl.style.display = "none";

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    statusEl.style.display = "none";
    answerEl.textContent = data.answer || "";
    const sources = Array.isArray(data.sources) ? data.sources : [];
    if (sources.length) {
      sourcesEl.innerHTML = sources
        .map(
          (s) =>
            `<button type="button" class="ask-source-item" data-doc-id="${escapeHtml(s.doc_id || "")}" data-page="${Number(s.page_idx) || 0}">
              <div class="ask-source-header">
                <span class="ask-source-title">${escapeHtml(s.title || s.doc_id || "Document")}</span>
                <span class="ask-source-page">p. ${(Number(s.page_idx) || 0) + 1}</span>
              </div>
              <div class="ask-source-snippet">${escapeHtml(s.snippet || "")}</div>
            </button>`,
        )
        .join("");
      sourcesWrap.style.display = "block";
    } else {
      sourcesEl.innerHTML = "";
      sourcesWrap.style.display = "none";
    }
    resultEl.style.display = "block";
  } catch (err) {
    statusEl.className = "ask-status is-error";
    statusEl.textContent = err?.message || "Could not answer right now.";
    statusEl.style.display = "block";
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

document.getElementById("btn-ask-toggle")?.addEventListener("click", openAskModal);
document.getElementById("btn-ask-close")?.addEventListener("click", () => closeAskModal());
document.getElementById("ask-modal")?.addEventListener("click", (e) => {
  if (e.target.id === "ask-modal") closeAskModal();
});
document.getElementById("ask-form")?.addEventListener("submit", submitAskQuestion);
document.getElementById("ask-sources")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-doc-id]");
  if (!btn || !btn.dataset.docId) return;
  closeAskModal();
  openReader(btn.dataset.docId, Number(btn.dataset.page || 0));
});

// --- Meetings list ---
function formatMeetingDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function closeMeetingsModal(restoreTab = true) {
  const modal = document.getElementById("meetings-modal");
  if (modal) modal.style.display = "none";
  if (restoreTab && typeof updateMacSectionTabActive === "function") {
    updateMacSectionTabActive(state.currentView);
  }
}

async function loadMeetingsList() {
  const listEl = document.getElementById("meetings-list");
  if (!listEl) return;
  listEl.innerHTML = `<p class="side-empty">Loading meetings…</p>`;
  try {
    const res = await fetch("/api/meetings");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const meetings = await res.json();
    if (!Array.isArray(meetings) || !meetings.length) {
      listEl.innerHTML = `<p class="side-empty">No meetings yet. Meetings sent from your Mac or Android app appear here.</p>`;
      return;
    }
    listEl.innerHTML = meetings
      .map((m) => {
        const status = m.status || "processing";
        const openBtn = m.doc_id
          ? `<button type="button" class="btn btn-sm btn-primary" data-meeting-doc="${escapeHtml(m.doc_id)}">Open notes</button>`
          : "";
        return `<div class="meeting-row">
          <div class="meeting-row-main">
            <div class="meeting-row-title">${escapeHtml(m.title || m.id)}</div>
            <div class="meeting-row-meta">${escapeHtml(formatMeetingDate(m.started_at))}</div>
          </div>
          <div class="meeting-row-actions">
            <span class="meeting-status-badge status-${escapeHtml(status)}">${escapeHtml(status)}</span>
            ${openBtn}
          </div>
        </div>`;
      })
      .join("");
  } catch (err) {
    listEl.innerHTML = `<p class="side-empty">Couldn't load meetings: ${escapeHtml(err?.message || "unknown error")}</p>`;
  }
}

async function openMeetingsModal() {
  const modal = document.getElementById("meetings-modal");
  if (!modal) return;
  modal.style.display = "flex";
  await loadMeetingsList();
}

document.getElementById("btn-meetings-toggle")?.addEventListener("click", openMeetingsModal);
document.getElementById("btn-meetings-close")?.addEventListener("click", () => closeMeetingsModal());
document.getElementById("btn-meetings-refresh")?.addEventListener("click", loadMeetingsList);
document.getElementById("meetings-modal")?.addEventListener("click", (e) => {
  if (e.target.id === "meetings-modal") closeMeetingsModal();
});
document.getElementById("meetings-list")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-meeting-doc]");
  if (!btn || !btn.dataset.meetingDoc) return;
  closeMeetingsModal();
  openReader(btn.dataset.meetingDoc, 0);
});
