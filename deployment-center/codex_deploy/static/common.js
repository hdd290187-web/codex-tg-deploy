(() => {
  "use strict";
  const byId = (id) => document.getElementById(id);
  const { lang, dataset: { prefix } } = document.documentElement;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  const messages = JSON.parse(byId("messages").content.textContent);
  const has = (key) => Object.hasOwn(messages, key);
  function t(key, params = {}) {
    const plural = `${key}.${params.count === 1 ? "one" : "other"}`;
    const resolved = "count" in params && has(plural) ? plural : key;
    if (!has(resolved)) return key;
    // One interpolation pass only. User data is never used as a format string or HTML.
    return messages[resolved].replace(/\{(\w+)\}/g, (token, name) => Object.hasOwn(params, name) ? String(params[name]) : token);
  }

  function showError(el, text) {
    el.textContent = text;
    el.classList.toggle("hidden", !text);
  }

  function explainFailure(path, status, detail) {
    const code = Array.isArray(detail) ? detail[0]?.msg?.replace(/^Value error, /, "") : detail?.code || detail;
    if (status === 503 && code === "config.failed" && has("config.saveFailed")) return t("config.saveFailed");
    if (code === "config.invalidGeneric" && path === "/api/deployments") return t("common.review");
    const known = typeof code === "string" && has(code) && /^(auth|telegram|provider|deploy|install|config|component|error)\./.test(code);
    if (known && (!csrf || ![401, 403].includes(status))) return t(code, detail?.params || {});
    if (status === 401 && path === "/api/login") return t("login.incorrect");
    if (status === 401 || status === 403) {
      const text = known ? t(code) : t(status === 401 ? "error.expired" : "error.denied");
      const box = byId("session-error");
      if (csrf) {
        box.querySelector("span").textContent = text;
        box.classList.remove("hidden");
      }
      return text;
    }
    if (status === 429) return t("error.rate");
    if (status === 404) return t("error.notFound");
    if (path.startsWith("/api/telegram/")) {
      if (path.endsWith("/bind")) return t("bot.unavailable");
      if ([409, 410].includes(status)) return t("bot.stale");
      return t(status === 422 ? "bot.missing" : "bot.invalid");
    }
    if (path === "/api/provider/models") return providerError(detail);
    if (status === 409) return t("error.conflict");
    if (status === 503 && path === "/api/deployments") return t("error.release");
    if (status === 422) {
      const field = Array.isArray(detail) && detail[0]?.loc?.[1];
      if (typeof field === "string" && /^\w{1,64}$/.test(field)) return t("error.invalid", { field });
      return t(path.startsWith("/api/config/") ? "config.invalidGeneric" : "error.invalidForm");
    }
    return t("error.request", { status });
  }

  function providerError(detail) {
    const message = String(detail || "");
    if (/HTTP (401|403)\b/.test(message)) return t("provider.auth");
    if (/SSRF|HTTPS|HTTP 3\d\d/.test(message)) return t("provider.blocked");
    return t("provider.failed");
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers);
    if (options.method === "POST" && csrf) headers.set("X-CSRF-Token", csrf);
    if (options.body) headers.set("Content-Type", "application/json");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 25000);
    try {
      const response = await fetch(prefix + path, {
        ...options, headers, signal: controller.signal, credentials: "same-origin", redirect: "error",
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) throw new Error(explainFailure(path, response.status, data?.detail));
      if (!data || typeof data !== "object") throw new Error(t("error.badData"));
      return data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error(t("error.timeout"));
      if (error instanceof TypeError) throw new Error(t("error.offline"));
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  function confirmAction(title, body, accept = t("common.confirm")) {
    const dialog = byId("confirm-dialog");
    if (dialog.open) return Promise.resolve(false);
    byId("confirm-title").textContent = title;
    byId("confirm-body").textContent = body;
    byId("confirm-accept").textContent = accept;
    dialog.returnValue = "cancel";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "accept"), { once: true });
      dialog.showModal();
    });
  }

  let changesPending = () => false;
  let leaving = false;
  const guardChanges = (test) => { changesPending = test; };
  async function canLeave() {
    return !changesPending() || await confirmAction(t("common.discard"), t("common.lost"), t("common.leave"));
  }
  window.addEventListener("beforeunload", (event) => {
    if (!leaving && changesPending()) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  document.querySelectorAll(".topbar a[href]").forEach((link) => {
    link.addEventListener("click", async (event) => {
      if (!changesPending() || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (await canLeave()) {
        leaving = true;
        location.assign(link.href);
      }
    });
  });
  window.addEventListener("pageshow", (event) => {
    // Don't restore sensitive form state after returning to a logged-out tab.
    if (event.persisted && csrf) { leaving = true; location.reload(); }
  });

  const url = new URL(location.href);
  if (url.searchParams.has("lang")) {
    url.searchParams.delete("lang");
    history.replaceState(null, "", url);
  }
  byId("locale").addEventListener("change", async (event) => {
    const language = event.target.value;
    event.target.value = lang;
    if (!await canLeave()) return;
    const next = new URL(location.href);
    next.searchParams.set("lang", language);
    leaving = true;
    location.assign(next);
  });
  byId("logout")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled || !await canLeave()) return;
    button.disabled = true;
    try {
      await api("/api/logout", { method: "POST" });
      leaving = true;
      location.replace(prefix + "/");
    } catch (error) {
      showError(byId("connection-status"), error.message);
      button.disabled = false;
    }
  });

  const prefs = byId("preference-menu");
  const toggle = byId("preferences");
  function showPreferences(open) {
    toggle.setAttribute("aria-expanded", String(open));
    prefs.classList.toggle("hidden", !open);
    if (open) byId("theme").focus();
  }
  toggle.addEventListener("click", () => showPreferences(prefs.classList.contains("hidden")));
  for (const type of ["click", "focusin"]) {
    document.addEventListener(type, (event) => {
      if (!prefs.contains(event.target) && !toggle.contains(event.target)) showPreferences(false);
    });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !prefs.classList.contains("hidden")) {
      showPreferences(false);
      toggle.focus();
    }
  });
  const remember = (key, value) => {
    try { localStorage.setItem(`codex-deploy.${key}`, value); } catch (_) { /* Session only. */ }
  };
  byId("theme").value = document.documentElement.dataset.theme;
  byId("theme").addEventListener("change", (event) => {
    document.documentElement.dataset.theme = event.target.value;
    remember("theme", event.target.value);
  });
  const zones = byId("timezone");
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
  zones.options[0].textContent += ` (${local})`;
  if (Intl.supportedValuesOf) {
    for (const zone of Intl.supportedValuesOf("timeZone")) {
      if (!["UTC", "Asia/Shanghai"].includes(zone)) zones.add(new Option(zone, zone));
    }
  }
  try {
    const saved = localStorage.getItem("codex-deploy.timezone");
    if (saved && Array.from(zones.options).some(o => o.value === saved)) zones.value = saved;
  } catch (_) { /* The browser's local zone is the default. */ }
  let formatter;
  function formatTimestamp(seconds) {
    const date = new Date(Number(seconds) * 1000);
    return seconds && Number.isFinite(date.getTime()) ? formatter.format(date) : "—";
  }
  function refreshTime() {
    formatter = new Intl.DateTimeFormat(lang, {
      timeZone: zones.value === "local" ? undefined : zones.value,
      month: "short", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    document.querySelectorAll("[data-time]").forEach((node) => { node.textContent = formatTimestamp(node.dataset.time); });
    document.dispatchEvent(new Event("zonechange"));
  }
  zones.addEventListener("change", () => { remember("timezone", zones.value); refreshTime(); });
  refreshTime();

  function maskSecret(input) {
    input.type = "password";
    const button = byId(`toggle-${input.id}`);
    button.setAttribute("aria-pressed", "false");
    button.setAttribute("aria-label", t("common.show", { field: button.dataset.field }));
  }
  document.querySelectorAll(".input-eye-btn").forEach((button) => {
    const input = byId(button.dataset.target);
    button.addEventListener("click", () => {
      if (input.type === "text") maskSecret(input);
      else {
        input.type = "text";
        button.setAttribute("aria-pressed", "true");
        button.setAttribute("aria-label", t("common.hide", { field: button.dataset.field }));
      }
      input.focus();
    });
    document.addEventListener("visibilitychange", () => { if (document.hidden) maskSecret(input); });
  });
  const network = byId("connection-status");
  const offline = () => showError(network, t("common.offline"));
  window.addEventListener("offline", offline);
  window.addEventListener("online", () => {
    showError(network, t("common.online"));
    setTimeout(() => { if (network.textContent === t("common.online")) showError(network, ""); }, 5000);
  });
  if (!navigator.onLine) offline();
  // Only signal publication. Each deployment tab reads its own authenticated defaults.
  let templateUpdates;
  if (csrf && typeof BroadcastChannel !== "undefined") {
    try { templateUpdates = new BroadcastChannel("codex-deploy.templates"); } catch (_) { /* Checked on submit. */ }
  }
  window.center = Object.freeze({ templateUpdates, api, byId, confirmAction, formatTimestamp, guardChanges, has, lang, maskSecret, providerError, showError, t });
})();
