/**
 * SmartInboxAI Web Frontend
 * Plain ES-module JavaScript — zero external dependencies, strict DOM safety
 * (textContent only, no untrusted innerHTML).
 */

const TOKEN_STORAGE_KEY = "smartinbox_secret_token";
const SCHEME_STORAGE_KEY = "color-scheme";
const REFRESH_DEBOUNCE_MS = 250;
const RECONNECT_BASE_MS = 5000;
const RECONNECT_MAX_MS = 60000;

const state = {
  token: "",
  activeTab: "inbox",
  dashboardVersion: "",
  storeVersion: null,
  dashboard: null,
  archiveFiles: [],
  rules: [],
  categories: [],
  eventSource: null,
  hasConnectedSSE: false,
  pendingRefresh: false,
  refreshTimer: null,
  reconnectTimer: null,
  reconnectDelay: RECONNECT_BASE_MS,
  queuedToasts: [],
  correctContext: null,
  previewContext: null,
  confirmResolve: null,
};

// ---------------------------------------------------------------------------
// DOM Helpers
// ---------------------------------------------------------------------------

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs)) {
    if (val === undefined || val === null || val === false) continue;
    if (key === "class") {
      node.className = val;
    } else if (key === "text") {
      node.textContent = val;
    } else if (key.startsWith("data-")) {
      node.setAttribute(key, String(val));
    } else if (key === "hidden") {
      node.hidden = Boolean(val);
    } else if (key === "disabled") {
      node.disabled = Boolean(val);
    } else {
      node.setAttribute(key, String(val));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(d);
}

function announce(message, urgent = false) {
  const region = $(urgent ? "live-assertive" : "live-polite");
  if (!region) return;
  region.textContent = "";
  requestAnimationFrame(() => {
    region.textContent = message;
  });
}

function isAnyModalOpen() {
  return Boolean(document.querySelector("dialog[open]"));
}

function showToast(message, variant = "info") {
  if (isAnyModalOpen()) {
    state.queuedToasts.push({ message, variant });
    return;
  }
  const region = $("toast-region");
  const toast = el("div", { class: `toast toast-${variant}`, role: "status" }, [
    el("span", { text: message }),
    el("button", {
      type: "button",
      class: "btn btn-ghost btn-sm",
      "aria-label": "Dismiss notification",
      text: "Dismiss",
    }),
  ]);
  const dismissBtn = toast.querySelector("button");
  let timer = null;

  const remove = () => {
    if (timer) clearTimeout(timer);
    toast.remove();
  };

  dismissBtn.addEventListener("click", remove);
  toast.addEventListener("focusin", () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  });
  toast.addEventListener("focusout", () => {
    timer = setTimeout(remove, 4000);
  });

  region.append(toast);
  announce(message, variant === "error");
  timer = setTimeout(remove, variant === "error" ? 7000 : 4500);
}

function flushQueuedToasts() {
  if (isAnyModalOpen() || state.queuedToasts.length === 0) return;
  const items = state.queuedToasts.splice(0, state.queuedToasts.length);
  for (const item of items) {
    showToast(item.message, item.variant);
  }
}

function setSyncStatus(mode, text) {
  const elStatus = $("sync-status");
  const elText = $("sync-status-text");
  elStatus.classList.remove("is-connected", "is-error");
  if (mode === "ok") elStatus.classList.add("is-connected");
  if (mode === "error") elStatus.classList.add("is-error");
  elText.textContent = text;
}

// ---------------------------------------------------------------------------
// Dialog Light-Dismiss Fallback (for browsers without `closedby`)
// ---------------------------------------------------------------------------

function installDialogEnhancements() {
  for (const dialog of document.querySelectorAll("dialog")) {
    dialog.addEventListener("close", () => {
      // Clear stale returnValue per modern-web-guidance dialog recommendations.
      if (dialog.id !== "confirm-dialog") {
        dialog.returnValue = "";
      }
      if (dialog.id === "preview-dialog") {
        $("preview-iframe").src = "about:blank";
        state.previewContext = null;
      }
      setTimeout(flushQueuedToasts, 40);
      if (!isAnyModalOpen() && state.pendingRefresh && state.token && !document.hidden) {
        state.pendingRefresh = false;
        loadDashboard().catch(() => {});
      }
    });
  }

  for (const btn of document.querySelectorAll("[data-close-dialog]")) {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-close-dialog");
      const dialog = $(targetId);
      if (dialog && dialog.open) dialog.close();
    });
  }

  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = outside(e, dialog);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e, dialog)) dialog.close();
      });
    }
  }
}

function askConfirm(title, message, confirmLabel = "Delete") {
  const dialog = $("confirm-dialog");
  $("confirm-title").textContent = title;
  $("confirm-message").textContent = message;
  $("confirm-action-btn").textContent = confirmLabel;
  dialog.returnValue = "";

  return new Promise((resolve) => {
    const onClose = () => {
      dialog.removeEventListener("close", onClose);
      const confirmed = dialog.returnValue === "confirm";
      dialog.returnValue = "";
      resolve(confirmed);
    };
    dialog.addEventListener("close", onClose);
    dialog.showModal();
  });
}

// ---------------------------------------------------------------------------
// API Client
// ---------------------------------------------------------------------------

function buildFileUrl(endpoint, source, relPath) {
  const params = new URLSearchParams({
    source,
    path: relPath,
    token: state.token,
  });
  return `${endpoint}?${params.toString()}`;
}

async function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) {
    headers.set("Authorization", `Bearer ${state.token}`);
  }
  const resp = await fetch(path, { ...options, headers });

  if (resp.status === 403) {
    disconnectEvents();
    setSyncStatus("error", "Invalid or missing token");
    openAuthDialog("Your access token was rejected. Please enter a valid SECRET_TOKEN.");
    throw new Error("Unauthorized");
  }

  let data = null;
  const contentType = resp.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    data = await resp.json();
  } else {
    data = await resp.text();
  }

  if (!resp.ok) {
    const detail = (data && data.detail) || `Request failed (${resp.status})`;
    throw new Error(detail);
  }
  return data;
}

// ---------------------------------------------------------------------------
// Authentication & Theme Settings
// ---------------------------------------------------------------------------

function readStoredToken() {
  try {
    const params = new URLSearchParams(window.location.search);
    const urlToken = params.get("token");
    if (urlToken) {
      localStorage.setItem(TOKEN_STORAGE_KEY, urlToken);
      params.delete("token");
      const query = params.toString();
      const nextUrl = `${window.location.pathname}${query ? `?${query}` : ""}${window.location.hash}`;
      window.history.replaceState({}, "", nextUrl);
      return urlToken;
    }
    return localStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch (_) {
    return "";
  }
}

function saveToken(token) {
  state.token = token;
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch (_) {}
}

function openAuthDialog(errorMessage = "") {
  const dialog = $("auth-dialog");
  const errEl = $("auth-error");
  errEl.textContent = errorMessage;
  errEl.hidden = !errorMessage;
  $("auth-token-input").value = "";
  if (!dialog.open) {
    dialog.showModal();
  }
  $("auth-token-input").focus();
}

function updateThemeUI() {
  const meta = document.querySelector('meta[name="color-scheme"]');
  let saved = "system";
  try {
    const stored = localStorage.getItem(SCHEME_STORAGE_KEY);
    if (stored === "light" || stored === "dark") saved = stored;
  } catch (_) {}

  meta.content = saved === "system" ? "light dark" : saved;
  const darkMql = window.matchMedia("(prefers-color-scheme: dark)");
  $("theme-system-label").textContent = `System default (Currently ${darkMql.matches ? "dark" : "light"})`;

  for (const radio of document.querySelectorAll('input[name="color-scheme-choice"]')) {
    radio.checked = radio.value === saved;
  }
}

function installSettings() {
  const mql = window.matchMedia("(prefers-color-scheme: dark)");
  mql.addEventListener("change", updateThemeUI);
  window.addEventListener("storage", (e) => {
    if (e.key === SCHEME_STORAGE_KEY) updateThemeUI();
  });

  $("settings-btn").addEventListener("click", () => {
    updateThemeUI();
    $("settings-dialog").showModal();
  });

  for (const radio of document.querySelectorAll('input[name="color-scheme-choice"]')) {
    radio.addEventListener("change", () => {
      try {
        if (radio.value === "system") {
          localStorage.removeItem(SCHEME_STORAGE_KEY);
        } else {
          localStorage.setItem(SCHEME_STORAGE_KEY, radio.value);
        }
      } catch (_) {}
      updateThemeUI();
    });
  }

  $("sign-out-btn").addEventListener("click", () => {
    $("settings-dialog").close();
    disconnectEvents();
    saveToken("");
    state.dashboard = null;
    state.dashboardVersion = "";
    state.storeVersion = null;
    state.pendingRefresh = false;
    setSyncStatus("idle", "Signed out");
    openAuthDialog();
  });

  updateThemeUI();
}

// ---------------------------------------------------------------------------
// Tabs (accessible roving selection + hidden="until-found")
// ---------------------------------------------------------------------------

const TAB_TITLES = {
  inbox: "Inbox & Decisions | SmartInboxAI",
  archive: "Archive & Correct | SmartInboxAI",
  memory: "AI Memory | SmartInboxAI",
  errors: "Errors | SmartInboxAI",
};

function selectTab(tabKey, { focusTab = false, refreshData = true } = {}) {
  state.activeTab = tabKey;
  document.title = TAB_TITLES[tabKey] || "SmartInboxAI";

  for (const tab of document.querySelectorAll('[role="tab"]')) {
    const isSelected = tab.getAttribute("data-tab") === tabKey;
    tab.setAttribute("aria-selected", String(isSelected));
    tab.tabIndex = isSelected ? 0 : -1;
    if (isSelected && focusTab) {
      tab.focus();
      tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  for (const panel of document.querySelectorAll('[role="tabpanel"]')) {
    const match = panel.getAttribute("data-panel") === tabKey;
    if (match) {
      panel.removeAttribute("hidden");
    } else {
      panel.hidden = "until-found";
    }
  }

  if (refreshData && state.token) {
    if (tabKey === "archive") loadArchive();
    if (tabKey === "memory") loadRules();
  }
}

function installTabs() {
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  for (const tab of tabs) {
    tab.addEventListener("click", () => {
      selectTab(tab.getAttribute("data-tab"));
    });
    tab.addEventListener("keydown", (e) => {
      const idx = tabs.indexOf(tab);
      let nextIdx = -1;
      if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      if (e.key === "Home") nextIdx = 0;
      if (e.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx >= 0) {
        e.preventDefault();
        selectTab(tabs[nextIdx].getAttribute("data-tab"), { focusTab: true });
      }
    });
  }

  for (const panel of document.querySelectorAll('[role="tabpanel"]')) {
    panel.addEventListener("beforematch", () => {
      selectTab(panel.getAttribute("data-panel"));
    });
  }

  $("jump-to-archive-btn").addEventListener("click", () => {
    selectTab("archive", { focusTab: true });
  });
}

// ---------------------------------------------------------------------------
// Data Loading & Live Updates (Server-Sent Events)
// ---------------------------------------------------------------------------

async function loadDashboard({ force = false } = {}) {
  if (!state.token) return;
  try {
    const data = await apiFetch("/api/dashboard");
    const isLive =
      state.eventSource && state.eventSource.readyState === EventSource.OPEN;
    setSyncStatus("ok", isLive ? "Live" : "Connected");
    state.pendingRefresh = false;
    if (typeof data.store_version === "number") {
      state.storeVersion = data.store_version;
    }

    if (!force && data.version === state.dashboardVersion) {
      return;
    }

    state.dashboardVersion = data.version;
    state.dashboard = data;
    state.categories = data.categories || [];
    updateCategoryControls(state.categories);
    updateBadges(data.counts);
    renderPending(data.pending || []);
    renderProcessingBanner(data.inbox_files || []);
    renderActivity(data.recent_activity || []);
    renderErrors(data.errors || []);

    if (state.activeTab === "archive") {
      await loadArchive();
    } else if (state.activeTab === "memory") {
      await loadRules();
    }
  } catch (err) {
    if (err.message !== "Unauthorized") {
      setSyncStatus("error", "Offline — retrying…");
    }
    throw err;
  }
}

async function loadArchive() {
  if (!state.token) return;
  const q = $("archive-search").value.trim();
  const cat = $("archive-category-filter").value;
  $("archive-clear-btn").hidden = !(q || cat);

  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (cat) params.set("category", cat);

  try {
    const data = await apiFetch(`/api/archive?${params.toString()}`);
    state.categories = data.categories || state.categories;
    state.archiveFiles = data.files || [];
    updateCategoryControls(state.categories);
    renderArchiveTable(state.archiveFiles);
  } catch (err) {
    if (err.message !== "Unauthorized") {
      showToast(`Could not load archive: ${err.message}`, "error");
    }
  }
}

async function loadRules() {
  if (!state.token) return;
  try {
    const data = await apiFetch("/api/learning/rules");
    state.rules = data.rules || [];
    $("badge-rules").textContent = String(state.rules.length);
    renderRules(state.rules);
  } catch (err) {
    if (err.message !== "Unauthorized") {
      showToast(`Could not load AI memory: ${err.message}`, "error");
    }
  }
}

function scheduleRefresh({ force = false } = {}) {
  if (state.refreshTimer) clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => {
    state.refreshTimer = null;
    if (!state.token) return;
    if (document.hidden || isAnyModalOpen()) {
      state.pendingRefresh = true;
      return;
    }
    loadDashboard({ force }).catch(() => {});
  }, REFRESH_DEBOUNCE_MS);
}

function scheduleReconnect() {
  if (state.reconnectTimer || document.hidden || !state.token) return;
  const delay = state.reconnectDelay;
  state.reconnectDelay = Math.min(state.reconnectDelay * 2, RECONNECT_MAX_MS);
  state.reconnectTimer = setTimeout(async () => {
    state.reconnectTimer = null;
    if (document.hidden || !state.token || state.eventSource) return;
    try {
      await loadDashboard();
      connectEvents();
    } catch (err) {
      if (err.message !== "Unauthorized") {
        scheduleReconnect();
      }
    }
  }, delay);
}

function connectEvents() {
  if (!state.token) return;
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  if (state.reconnectTimer) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }

  const url = `/api/events?token=${encodeURIComponent(state.token)}`;
  const es = new EventSource(url);
  state.eventSource = es;

  es.addEventListener("connected", (event) => {
    if (state.eventSource !== es) return;
    let serverVersion = null;
    try {
      const payload = JSON.parse(event.data || "{}");
      if (typeof payload.version === "number") {
        serverVersion = payload.version;
      }
    } catch (_) {}

    const wasConnected = state.hasConnectedSSE;
    state.hasConnectedSSE = true;
    state.reconnectDelay = RECONNECT_BASE_MS;
    setSyncStatus("ok", "Live");

    const needsSync =
      wasConnected ||
      state.pendingRefresh ||
      (serverVersion !== null && serverVersion !== state.storeVersion);

    if (needsSync) {
      if (document.hidden || isAnyModalOpen()) {
        state.pendingRefresh = true;
      } else {
        scheduleRefresh();
      }
    }
  });

  es.addEventListener("update", () => {
    if (state.eventSource !== es) return;
    if (document.hidden || isAnyModalOpen()) {
      state.pendingRefresh = true;
      return;
    }
    scheduleRefresh();
  });

  es.onerror = () => {
    if (state.eventSource !== es) return;
    if (es.readyState === EventSource.CLOSED) {
      es.close();
      state.eventSource = null;
      setSyncStatus("error", "Disconnected");
      scheduleReconnect();
    } else {
      setSyncStatus("error", "Reconnecting…");
    }
  };
}

function disconnectEvents() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  if (state.refreshTimer) {
    clearTimeout(state.refreshTimer);
    state.refreshTimer = null;
  }
  if (state.reconnectTimer) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
  state.hasConnectedSSE = false;
  state.reconnectDelay = RECONNECT_BASE_MS;
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

function updateBadges(counts = {}) {
  const pending = counts.pending || 0;
  const errors = counts.errors || 0;

  const badgePending = $("badge-pending");
  badgePending.textContent = String(pending);
  badgePending.hidden = pending === 0;

  $("badge-archive").textContent = String(counts.archive || 0);
  $("badge-rules").textContent = String(counts.rules || 0);

  const badgeErrors = $("badge-errors");
  badgeErrors.textContent = String(errors);
  badgeErrors.hidden = errors === 0;
}

function updateCategoryControls(categories) {
  const datalist = $("category-datalist");
  datalist.replaceChildren(...categories.map((cat) => el("option", { value: cat })));

  const select = $("archive-category-filter");
  const current = select.value;
  select.replaceChildren(
    el("option", { value: "", text: "All folders" }),
    el("option", { value: "__root__", text: "Archive root" }),
    ...categories.map((cat) => el("option", { value: cat, text: cat }))
  );
  select.value = current;
}

function renderProcessingBanner(inboxFiles) {
  const banner = $("processing-banner");
  if (!inboxFiles.length) {
    banner.hidden = true;
    return;
  }
  const names = inboxFiles.map((f) => f.filename).slice(0, 3).join(", ");
  const extra = inboxFiles.length > 3 ? ` +${inboxFiles.length - 3} more` : "";
  $("processing-banner-text").textContent = `Processing ${inboxFiles.length} document(s) in Inbox: ${names}${extra}`;
  banner.hidden = false;
}

function buildThumbnail(source, relPath, filename) {
  const btn = el("button", {
    type: "button",
    class: "thumb-btn",
    "aria-label": `Preview ${filename}`,
  });

  const img = el("img", {
    src: buildFileUrl("/api/files/preview", source, relPath),
    alt: `First page preview of ${filename}`,
    loading: "lazy",
  });

  const fallback = () => {
    img.remove();
    btn.append(
      el("div", { class: "thumb-fallback" }, [
        el("span", { "aria-hidden": "true", text: filename.split(".").pop().toUpperCase() }),
        el("span", { text: "Open preview" }),
      ])
    );
  };

  img.addEventListener("error", fallback, { once: true });
  btn.append(img);
  btn.addEventListener("click", () => {
    openPreviewDialog({ source, path: relPath, filename });
  });
  return btn;
}

function renderPending(items) {
  const container = $("pending-list");
  if (!items.length) {
    container.replaceChildren(
      el("div", { class: "empty-state" }, [
        el("p", { class: "empty-state-title", text: "All caught up" }),
        el("p", { text: "No documents are waiting for a folder decision right now." }),
      ])
    );
    return;
  }

  const cards = items.map((item) => {
    const meta = item.metadata;
    const actionsRow = el("div", { class: "decision-actions" });

    if (meta && meta.suggested_category) {
      const createLabel = item.suggested_exists
        ? `File → ${meta.suggested_category}`
        : `Create & File → ${meta.suggested_category}`;
      const createBtn = el("button", {
        type: "button",
        class: "btn btn-primary btn-sm",
        text: createLabel,
      });
      createBtn.addEventListener("click", () =>
        decidePending(item.filename, { action: "create" }, createBtn)
      );
      actionsRow.append(createBtn);
    }

    if (meta && meta.alternative_1 && meta.alternative_1 !== meta.suggested_category) {
      const alt1Btn = el("button", {
        type: "button",
        class: "btn btn-secondary btn-sm",
        text: `→ ${meta.alternative_1}`,
      });
      alt1Btn.addEventListener("click", () =>
        decidePending(item.filename, { action: "alt1", learn: true }, alt1Btn)
      );
      actionsRow.append(alt1Btn);
    }

    if (
      meta &&
      meta.alternative_2 &&
      meta.alternative_2 !== meta.suggested_category &&
      meta.alternative_2 !== meta.alternative_1
    ) {
      const alt2Btn = el("button", {
        type: "button",
        class: "btn btn-secondary btn-sm",
        text: `→ ${meta.alternative_2}`,
      });
      alt2Btn.addEventListener("click", () =>
        decidePending(item.filename, { action: "alt2", learn: true }, alt2Btn)
      );
      actionsRow.append(alt2Btn);
    }

    const customBtn = el("button", {
      type: "button",
      class: "btn btn-secondary btn-sm",
      text: "Choose Folder…",
    });
    customBtn.addEventListener("click", () => {
      openCorrectDialog({
        mode: "pending",
        filename: item.filename,
        currentCategory: meta ? meta.suggested_category : "",
        suggestedCategory: meta ? meta.suggested_category : "",
      });
    });
    actionsRow.append(customBtn);

    const rejectBtn = el("button", {
      type: "button",
      class: "btn btn-danger-outline btn-sm",
      text: "Reject",
    });
    rejectBtn.addEventListener("click", async () => {
      const ok = await askConfirm(
        "Reject document?",
        `Move "${item.filename}" to the Errors folder?`,
        "Reject"
      );
      if (ok) decidePending(item.filename, { action: "reject" }, rejectBtn);
    });
    actionsRow.append(rejectBtn);

    const suggestionBlock = meta
      ? el("div", { class: "suggestion-box" }, [
          el("span", {
            class: "badge badge-accent",
            text: item.suggested_exists ? "Existing folder" : "New folder suggested",
          }),
          el("span", { class: "suggestion-label", text: "AI suggestion:" }),
          el("strong", { text: meta.suggested_category }),
        ])
      : el("div", { class: "suggestion-box" }, [
          el("span", { class: "badge badge-warning", text: "Needs manual sorting" }),
          el("span", {
            class: "suggestion-label",
            text: "This file is in pending without AI metadata (e.g. after a restart).",
          }),
        ]);

    return el("article", { class: "decision-card" }, [
      buildThumbnail("pending", item.filename, item.filename),
      el("div", { class: "decision-body" }, [
        el("div", { class: "decision-header" }, [
          el("div", {}, [
            el("h3", { class: "doc-title", text: item.filename }),
            el("p", {
              class: "doc-meta",
              text: `${formatBytes(item.size_bytes)} · Received ${formatDate(item.created_at)}${
                item.original_filename && item.original_filename !== item.filename
                  ? ` · Originally ${item.original_filename}`
                  : ""
              }`,
            }),
          ]),
        ]),
        suggestionBlock,
        actionsRow,
      ]),
    ]);
  });

  container.replaceChildren(...cards);
}

const STATUS_BADGE = {
  auto_filed: { label: "Auto-filed", cls: "badge-success" },
  filed_by_user: { label: "Filed by you", cls: "badge-accent" },
  corrected: { label: "Corrected · Learned", cls: "badge-purple" },
  pending: { label: "Pending", cls: "badge-warning" },
  rejected: { label: "Rejected", cls: "badge-danger" },
  error: { label: "Error", cls: "badge-danger" },
};

function renderActivity(items) {
  const container = $("activity-list");
  if (!items.length) {
    container.replaceChildren(
      el("div", { class: "empty-state" }, [
        el("p", { class: "empty-state-title", text: "No activity yet" }),
        el("p", { text: "Newly processed documents and your sorting decisions will appear here." }),
      ])
    );
    return;
  }

  const rows = items.map((item) => {
    const info = STATUS_BADGE[item.status] || { label: item.status, cls: "badge-neutral" };
    const actions = el("div", { class: "activity-actions" });

    if (item.can_correct) {
      const relPath = item.category ? `${item.category}/${item.filename}` : item.filename;
      const previewBtn = el("button", {
        type: "button",
        class: "btn btn-ghost btn-sm",
        text: "Preview",
      });
      previewBtn.addEventListener("click", () => {
        openPreviewDialog({
          source: "archive",
          path: relPath,
          filename: item.filename,
          category: item.category,
          canCorrect: true,
        });
      });

      const correctBtn = el("button", {
        type: "button",
        class: "btn btn-secondary btn-sm",
        text: "Correct Folder",
      });
      correctBtn.addEventListener("click", () => {
        openCorrectDialog({
          mode: "archive",
          filename: item.filename,
          currentCategory: item.category || "",
        });
      });
      actions.append(previewBtn, correctBtn);
    }

    const detailParts = [];
    if (item.category) {
      if (item.previous_category && item.previous_category !== item.category) {
        detailParts.push(`Moved from ${item.previous_category} → ${item.category}`);
      } else {
        detailParts.push(`Folder: ${item.category}`);
      }
    } else if (item.message) {
      detailParts.push(item.message);
    }
    detailParts.push(formatDate(item.timestamp));

    return el("div", { class: "activity-row" }, [
      el("div", { class: "activity-main" }, [
        el("div", { class: "activity-top" }, [
          el("span", { class: `badge ${info.cls}`, text: info.label }),
          el("span", { class: "activity-filename", text: item.filename }),
        ]),
        el("p", { class: "activity-detail", text: detailParts.join(" · ") }),
      ]),
      actions,
    ]);
  });

  container.replaceChildren(...rows);
}

function renderArchiveTable(files) {
  const wrapper = $("archive-table-region");
  const tbody = $("archive-tbody");
  const empty = $("archive-empty");

  if (!files.length) {
    wrapper.hidden = true;
    empty.hidden = false;
    empty.replaceChildren(
      el("p", { class: "empty-state-title", text: "No matching archive files" }),
      el("p", { text: "Try clearing your search filter or upload a new document." })
    );
    return;
  }

  wrapper.hidden = false;
  empty.hidden = true;

  const rows = files.map((file) => {
    const previewBtn = el("button", {
      type: "button",
      class: "btn btn-ghost btn-sm",
      text: "Preview",
    });
    previewBtn.addEventListener("click", () => {
      openPreviewDialog({
        source: "archive",
        path: file.rel_path,
        filename: file.filename,
        category: file.category,
        canCorrect: true,
      });
    });

    const correctBtn = el("button", {
      type: "button",
      class: "btn btn-secondary btn-sm",
      text: "Correct / Move",
    });
    correctBtn.addEventListener("click", () => {
      openCorrectDialog({
        mode: "archive",
        filename: file.filename,
        currentCategory: file.category,
      });
    });

    return el("tr", {}, [
      el("th", { scope: "row", text: file.filename }),
      el("td", { "data-label": "Current Folder" }, [
        el("span", {
          class: "badge badge-neutral",
          text: file.category || "Archive root",
        }),
      ]),
      el("td", { "data-label": "Size", text: formatBytes(file.size_bytes) }),
      el("td", { "data-label": "Modified", text: formatDate(file.modified_at) }),
      el("td", { class: "col-actions", "data-label": "Actions" }, [
        el("div", { class: "row-actions" }, [previewBtn, correctBtn]),
      ]),
    ]);
  });

  tbody.replaceChildren(...rows);
}

function renderRules(rules) {
  const container = $("rules-list");
  if (!rules.length) {
    container.replaceChildren(
      el("div", { class: "empty-state" }, [
        el("p", { class: "empty-state-title", text: "No learned rules yet" }),
        el("p", {
          text: "Correct a wrongly filed document or add a sorting rule manually to start teaching SmartInboxAI.",
        }),
      ])
    );
    return;
  }

  const cards = rules.map((rule) => {
    const flow = el("div", { class: "rule-flow" });
    if (rule.wrong_category) {
      flow.append(
        el("span", { class: "badge badge-danger", text: `Not ${rule.wrong_category}` }),
        el("span", { "aria-hidden": "true", text: "→" })
      );
    }
    flow.append(el("span", { class: "badge badge-success", text: rule.correct_category }));

    const chips = el("div", { class: "chip-group" });
    for (const kw of rule.keywords || []) {
      chips.append(el("span", { class: "chip", text: kw }));
    }

    const deleteBtn = el("button", {
      type: "button",
      class: "btn btn-danger-outline btn-sm",
      text: "Delete",
    });
    deleteBtn.addEventListener("click", async () => {
      const ok = await askConfirm(
        "Delete sorting rule?",
        `SmartInboxAI will stop using this rule for "${rule.correct_category}".`,
        "Delete rule"
      );
      if (!ok) return;
      try {
        await apiFetch(`/api/learning/rules/${encodeURIComponent(rule.id)}`, {
          method: "DELETE",
        });
        showToast("Sorting rule deleted.", "success");
        await loadRules();
        await loadDashboard({ force: true });
      } catch (err) {
        showToast(`Could not delete rule: ${err.message}`, "error");
      }
    });

    const sourceLabel = rule.source_filename
      ? `From ${rule.source_filename}`
      : "Manual rule";

    return el("article", { class: "rule-card" }, [
      flow,
      el("p", { class: "rule-text", text: rule.rule }),
      rule.keywords && rule.keywords.length ? chips : null,
      el("div", { class: "rule-footer" }, [
        el("span", { text: `${sourceLabel} · ${formatDate(rule.created_at)}` }),
        deleteBtn,
      ]),
    ]);
  });

  container.replaceChildren(...cards);
}

function renderErrors(errors) {
  const container = $("errors-list");
  if (!errors.length) {
    container.replaceChildren(
      el("div", { class: "empty-state" }, [
        el("p", { class: "empty-state-title", text: "No failed documents" }),
        el("p", { text: "All processed files completed without errors." }),
      ])
    );
    return;
  }

  const cards = errors.map((item) => {
    const previewBtn = el("button", {
      type: "button",
      class: "btn btn-ghost btn-sm",
      text: "Preview",
    });
    previewBtn.addEventListener("click", () => {
      openPreviewDialog({
        source: "error",
        path: item.filename,
        filename: item.filename,
      });
    });

    const retryBtn = el("button", {
      type: "button",
      class: "btn btn-primary btn-sm",
      text: "Retry AI Pipeline",
    });
    retryBtn.addEventListener("click", () =>
      runErrorAction({ filename: item.filename, action: "retry" }, retryBtn)
    );

    const fileManuallyBtn = el("button", {
      type: "button",
      class: "btn btn-secondary btn-sm",
      text: "File Manually…",
    });
    fileManuallyBtn.addEventListener("click", () => {
      openCorrectDialog({
        mode: "error",
        filename: item.filename,
        currentCategory: "Errors",
      });
    });

    const deleteBtn = el("button", {
      type: "button",
      class: "btn btn-danger-outline btn-sm",
      text: "Delete",
    });
    deleteBtn.addEventListener("click", async () => {
      const ok = await askConfirm(
        "Delete error file?",
        `Permanently delete "${item.filename}" and its error log?`,
        "Delete"
      );
      if (ok) runErrorAction({ filename: item.filename, action: "delete" }, deleteBtn);
    });

    return el("article", { class: "error-card" }, [
      el("div", { class: "decision-header" }, [
        el("div", {}, [
          el("h3", { class: "doc-title", text: item.filename }),
          el("p", {
            class: "doc-meta",
            text: `${formatBytes(item.size_bytes)} · ${formatDate(item.modified_at)}`,
          }),
        ]),
        el("span", { class: "badge badge-danger", text: "Error" }),
      ]),
      item.error_message
        ? el("pre", { class: "error-log-box", text: item.error_message })
        : null,
      el("div", { class: "decision-actions" }, [
        previewBtn,
        retryBtn,
        fileManuallyBtn,
        deleteBtn,
      ]),
    ]);
  });

  container.replaceChildren(...cards);
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

async function decidePending(filename, payload, triggerBtn) {
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const result = await apiFetch(
      `/api/pending/${encodeURIComponent(filename)}/decide`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }
    );
    const suffix = result.learned_rule ? " Learned a new sorting rule." : "";
    showToast(`${result.message}${suffix}`, "success");
    await loadDashboard({ force: true });
  } catch (err) {
    showToast(`Decision failed: ${err.message}`, "error");
    if (triggerBtn) triggerBtn.disabled = false;
  }
}

async function runErrorAction(payload, triggerBtn) {
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const result = await apiFetch("/api/errors/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showToast(result.message, "success");
    await loadDashboard({ force: true });
  } catch (err) {
    showToast(`Action failed: ${err.message}`, "error");
    if (triggerBtn) triggerBtn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Modals: Preview, Correct / Move, Manual Rule
// ---------------------------------------------------------------------------

function openPreviewDialog(ctx) {
  state.previewContext = ctx;
  $("preview-title").textContent = ctx.filename;
  $("preview-subtitle").textContent =
    ctx.source === "archive"
      ? `Archive folder: ${ctx.category || "Archive root"}`
      : ctx.source === "pending"
        ? "Pending decision"
        : "Error folder";

  const url = buildFileUrl("/api/files/pdf", ctx.source, ctx.path);
  $("preview-iframe").src = url;
  $("preview-external-link").href = url;
  const downloadLink = $("preview-download-link");
  downloadLink.hidden = ctx.filename.toLowerCase().endsWith(".pdf");
  downloadLink.href = buildFileUrl("/api/files/download", ctx.source, ctx.path);

  const correctBtn = $("preview-correct-btn");
  correctBtn.hidden = !(ctx.source === "archive" && ctx.canCorrect !== false);

  $("preview-dialog").showModal();
}

function updateFolderMatchStatus() {
  const value = $("correct-target-input").value.trim().replace(/^\/+|\/+$/g, "");
  const statusEl = $("correct-folder-status");
  statusEl.classList.remove("is-existing", "is-new");

  if (!value) {
    statusEl.textContent = "";
    return;
  }
  const exists = state.categories.some((c) => c.toLowerCase() === value.toLowerCase());
  if (exists) {
    statusEl.classList.add("is-existing");
    statusEl.textContent = "Existing folder — file will be moved directly here.";
  } else {
    statusEl.classList.add("is-new");
    statusEl.textContent = "New folder — will be created automatically in Archive.";
  }
}

function openCorrectDialog(ctx) {
  state.correctContext = ctx;
  const dialog = $("correct-dialog");

  $("correct-error").hidden = true;
  $("correct-error").textContent = "";
  $("correct-subtitle").textContent = ctx.filename;
  $("correct-current-badge").textContent = ctx.currentCategory || "Archive root";
  $("correct-filename-input").value = ctx.filename;
  $("correct-note-input").value = "";
  $("correct-learn-checkbox").checked = ctx.mode !== "error";
  $("correct-remove-empty-checkbox").checked = false;

  const isArchive = ctx.mode === "archive";
  const isError = ctx.mode === "error";

  $("correct-title").textContent = isArchive
    ? "Correct Document Folder"
    : isError
      ? "File Error Document Manually"
      : "Choose Folder for Pending Document";

  $("correct-target-input").value = isArchive
    ? ""
    : ctx.suggestedCategory || "";

  $("correct-note-field").hidden = isError;
  $("correct-learn-row").hidden = isError;
  $("correct-remove-empty-row").hidden = !isArchive || !ctx.currentCategory;
  $("correct-submit-btn").textContent = isError
    ? "Move to Folder"
    : "Move & Teach AI";

  const chips = $("correct-category-chips");
  const quickCats = state.categories.filter((c) => c !== ctx.currentCategory).slice(0, 12);
  chips.replaceChildren(
    ...quickCats.map((cat) => {
      const chip = el("button", { type: "button", class: "chip-btn", text: cat });
      chip.addEventListener("click", () => {
        $("correct-target-input").value = cat;
        updateFolderMatchStatus();
        $("correct-target-input").focus();
      });
      return chip;
    })
  );

  updateFolderMatchStatus();
  dialog.showModal();
  $("correct-target-input").focus();
}

function installModalHandlers() {
  // Auth form
  $("toggle-token-visibility").addEventListener("click", () => {
    const input = $("auth-token-input");
    const btn = $("toggle-token-visibility");
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    btn.setAttribute("aria-pressed", String(!showing));
    btn.setAttribute("aria-label", showing ? "Show token" : "Hide token");
    $("eye-open-icon").hidden = !showing;
    $("eye-off-icon").hidden = showing;
  });

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const token = $("auth-token-input").value.trim();
    if (!token) return;
    const submitBtn = $("auth-submit-btn");
    submitBtn.disabled = true;
    try {
      const resp = await fetch("/api/dashboard", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!resp.ok) {
        $("auth-error").textContent = "Invalid token. Please check SECRET_TOKEN and try again.";
        $("auth-error").hidden = false;
        return;
      }
      saveToken(token);
      $("auth-dialog").close();
      await loadDashboard({ force: true });
      connectEvents();
      showToast("Connected to SmartInboxAI.", "success");
    } catch (_) {
      $("auth-error").textContent = "Could not reach the server. Please try again.";
      $("auth-error").hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Correct dialog
  $("correct-target-input").addEventListener("input", updateFolderMatchStatus);

  $("correct-preview-btn").addEventListener("click", () => {
    const ctx = state.correctContext;
    if (!ctx) return;
    const source = ctx.mode === "archive" ? "archive" : ctx.mode === "pending" ? "pending" : "error";
    const relPath =
      ctx.mode === "archive"
        ? ctx.currentCategory
          ? `${ctx.currentCategory}/${ctx.filename}`
          : ctx.filename
        : ctx.filename;
    openPreviewDialog({ source, path: relPath, filename: ctx.filename, category: ctx.currentCategory });
  });

  $("preview-correct-btn").addEventListener("click", () => {
    const ctx = state.previewContext;
    if (!ctx) return;
    $("preview-dialog").close();
    openCorrectDialog({
      mode: "archive",
      filename: ctx.filename,
      currentCategory: ctx.category || "",
    });
  });

  $("correct-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const ctx = state.correctContext;
    if (!ctx) return;

    const targetCategory = $("correct-target-input").value.trim();
    const newFilename = $("correct-filename-input").value.trim();
    const userNote = $("correct-note-input").value.trim();
    const learn = $("correct-learn-checkbox").checked;
    const removeEmpty = $("correct-remove-empty-checkbox").checked;
    const errEl = $("correct-error");
    const submitBtn = $("correct-submit-btn");

    errEl.hidden = true;
    submitBtn.disabled = true;

    try {
      let result;
      if (ctx.mode === "archive") {
        result = await apiFetch("/api/archive/correct", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            current_category: ctx.currentCategory,
            filename: ctx.filename,
            target_category: targetCategory,
            new_filename: newFilename !== ctx.filename ? newFilename : null,
            user_note: userNote,
            learn,
            remove_empty_source: removeEmpty,
          }),
        });
      } else if (ctx.mode === "pending") {
        result = await apiFetch(
          `/api/pending/${encodeURIComponent(ctx.filename)}/decide`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              action: "custom",
              target_category: targetCategory,
              new_filename: newFilename !== ctx.filename ? newFilename : null,
              user_note: userNote,
              learn,
            }),
          }
        );
      } else {
        result = await apiFetch("/api/errors/action", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            filename: ctx.filename,
            action: "move",
            target_category: targetCategory,
          }),
        });
      }

      $("correct-dialog").close();
      await loadDashboard({ force: true });
      const msg = result.learned_rule
        ? `${result.message} AI learned: "${result.learned_rule.rule}"`
        : result.message;
      showToast(msg, "success");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Manual Rule dialog
  $("add-rule-btn").addEventListener("click", () => {
    $("rule-form").reset();
    $("rule-error").hidden = true;
    $("rule-dialog").showModal();
  });

  $("rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const submitBtn = $("rule-submit-btn");
    const errEl = $("rule-error");
    errEl.hidden = true;
    submitBtn.disabled = true;

    const keywords = $("rule-keywords-input")
      .value.split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    try {
      await apiFetch("/api/learning/rules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          correct_category: $("rule-correct-input").value.trim(),
          wrong_category: $("rule-wrong-input").value.trim(),
          rule: $("rule-text-input").value.trim(),
          keywords,
        }),
      });
      $("rule-dialog").close();
      await loadRules();
      await loadDashboard({ force: true });
      showToast("Sorting rule saved to AI Memory.", "success");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });
}

// ---------------------------------------------------------------------------
// File Upload (button & drag-and-drop)
// ---------------------------------------------------------------------------

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []).filter((f) =>
    /\.(pdf|docx|xlsx|xls|pptx|ppt|odt|ods|odp)$/i.test(f.name)
  );
  if (!files.length) {
    showToast("Please select PDF, Word, Excel, PowerPoint, or OpenDocument files.", "error");
    return;
  }

  const label = $("upload-progress-label");
  label.hidden = false;
  let uploaded = 0;

  for (const file of files) {
    label.textContent = `Uploading ${file.name}…`;
    try {
      const buf = await file.arrayBuffer();
      await apiFetch(
        `/api/inbox/upload?filename=${encodeURIComponent(file.name)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: buf,
        }
      );
      uploaded += 1;
    } catch (err) {
      showToast(`Upload failed for ${file.name}: ${err.message}`, "error");
    }
  }

  label.hidden = true;
  if (uploaded > 0) {
    showToast(
      uploaded === 1
        ? "Uploaded 1 document to Inbox. Processing will start shortly."
        : `Uploaded ${uploaded} documents to Inbox. Processing will start shortly.`,
      "success"
    );
    await loadDashboard({ force: true });
  }
}

function installUploadHandlers() {
  const input = $("pdf-file-input");
  const trigger = () => input.click();

  $("upload-btn").addEventListener("click", trigger);
  $("drop-upload-trigger").addEventListener("click", trigger);

  input.addEventListener("change", () => {
    if (input.files && input.files.length) {
      uploadFiles(input.files);
      input.value = "";
    }
  });

  const dropZone = $("drop-zone");
  for (const evName of ["dragenter", "dragover"]) {
    dropZone.addEventListener(evName, (e) => {
      e.preventDefault();
      dropZone.classList.add("is-dragover");
    });
  }
  for (const evName of ["dragleave", "drop"]) {
    dropZone.addEventListener(evName, (e) => {
      e.preventDefault();
      dropZone.classList.remove("is-dragover");
    });
  }
  dropZone.addEventListener("drop", (e) => {
    if (e.dataTransfer && e.dataTransfer.files) {
      uploadFiles(e.dataTransfer.files);
    }
  });
}

// ---------------------------------------------------------------------------
// Archive Filter & Boot
// ---------------------------------------------------------------------------

function installArchiveFilter() {
  let debounceTimer = null;
  $("archive-filter-form").addEventListener("submit", (e) => {
    e.preventDefault();
    loadArchive();
  });
  $("archive-search").addEventListener("input", () => {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(loadArchive, 180);
  });
  $("archive-category-filter").addEventListener("change", loadArchive);
  $("archive-clear-btn").addEventListener("click", () => {
    $("archive-search").value = "";
    $("archive-category-filter").value = "";
    loadArchive();
  });
}

function init() {
  installDialogEnhancements();
  installSettings();
  installTabs();
  installModalHandlers();
  installUploadHandlers();
  installArchiveFilter();

  $("refresh-btn").addEventListener("click", () => {
    loadDashboard({ force: true }).catch(() => {});
    showToast("Refreshed.", "info");
  });

  window.addEventListener("pagehide", disconnectEvents);

  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !state.token) return;
    if (!state.eventSource) {
      connectEvents();
    }
    if (state.pendingRefresh && !isAnyModalOpen()) {
      state.pendingRefresh = false;
      loadDashboard().catch(() => {});
    }
  });

  state.token = readStoredToken();
  if (!state.token) {
    openAuthDialog();
  } else {
    loadDashboard({ force: true })
      .then(connectEvents)
      .catch(() => {
        if (state.token) scheduleReconnect();
      });
  }
}

init();
