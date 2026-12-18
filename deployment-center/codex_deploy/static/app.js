(() => {
  "use strict";
  const { api, byId, confirmAction, formatTimestamp, guardChanges, has, lang, maskSecret, providerError, showError, t } = window.center;
  const post = (path, data = {}) => api(path, { method: "POST", body: JSON.stringify(data) });
  const form = byId("deploy-form");
  const engines = ["codex", "claude"];
  const state = {
    bound: false, bindingTimer: null, bindingSeq: 0, verifiedToken: false, busy: false, dirty: false,
    deploymentId: null, deploymentTimer: null, command: "", expiresAt: 0, expiryTimer: null,
    componentBusy: false, componentHistory: [], componentJobTimer: null, pendingRollbackId: "",
  };
  const el = (tag, text, cls = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = cls;
    return node;
  };
  const button = (id, text, action) => {
    const node = el("button", text, "button-secondary");
    node.id = id;
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  };
  function statusLabel(namespace, code) {
    const key = `${namespace}.${code}`;
    return has(key) ? t(key) : t("common.unknown");
  }
  function statusPillClass(status) {
    if (["SUCCESS", "SUCCEEDED", "NO_UPDATE"].includes(status)) return "pill pill-success";
    if (["FAILED", "EXPIRED", "BLOCKED", "SIGNATURE_INVALID"].includes(status)) return "pill pill-danger";
    if (["WAITING", "CLAIMED", "PENDING", "RUNNING"].includes(status)) return "pill pill-warning";
    return "pill pill-neutral";
  }
  function setBadge(node, text, cls) {
    node.textContent = text;
    node.className = cls;
  }
  guardChanges(() => state.dirty || Boolean(state.command) || Boolean(token.value && !state.verifiedToken));
  const edited = new Set();
  form.addEventListener("input", (event) => {
    if (event.target.id !== "bot-token") state.dirty = true;
    edited.add(event.target.id);
  });
  function updateDefault(select, value) {
    const keep = edited.has(select.id) ? select.value : value;
    for (const option of select.options) option.defaultSelected = option.value === value;
    select.value = keep;
  }
  function expand(id, open) {
    byId(`toggle-${id}`).setAttribute("aria-expanded", String(open));
    byId(`panel-${id}`).classList.toggle("hidden", !open);
  }
  for (const id of ["step-2", "step-3", "step-4", "legacy-migrate"]) {
    const trigger = byId(`toggle-${id}`);
    trigger.addEventListener("click", () => expand(id, trigger.getAttribute("aria-expanded") !== "true"));
  }

  // Scope each key and catalog to one provider address. No credentials in browser storage.
  function enginesWithMode(mode) {
    return engines.filter(id => providers[id] && providers[id].getMode() === mode)
      .map(id => id === "codex" ? "Codex" : "Claude Code").join(", ");
  }
  function updateCredentialsHint() {
    const unchanged = enginesWithMode(undefined);
    const disabled = enginesWithMode("unconfigured");
    showError(byId("credentials-hint"), state.bound && unchanged ? t("home.usingApi", { engines: unchanged }) : "");
    showError(byId("disable-hint"), disabled ? t("home.disable", { engines: disabled }) : "");
  }
  const providers = {};
  for (const engine of engines) {
    const codex = engine === "codex";
    const stem = codex ? "" : "claude-";
    const mode = byId(`${engine}-provider`);
    const url = byId(`${stem}base-url`);
    const key = byId(`${stem}api-key`);
    const model = byId(`${stem}model`);
    const effort = byId(`${stem}effort`);
    const picker = byId(`${engine}-model-select`);
    const presets = byId(`${engine}-model-presets`);
    const defaults = Array.from(presets.options, (option) => option.value);
    const result = byId(`${engine}-probe-result`);
    const caps = byId(`${engine}-capabilities`);
    const summary = byId(codex ? "step-2-summary" : "step-3-summary");
    const error = byId(`${engine}-pair-error`);
    const probe = byId(`${engine}-test-models`);
    const official = mode.dataset.official;
    const name = codex ? "Codex" : "Claude Code";
    let generation = 0;
    let details;
    let keyFor = "";
    let endpointChanged = false;
    const isCustom = () => mode.value === "custom";
    const cliLogin = () => codex && mode.value === "login";
    const disabled = () => mode.value === "unconfigured";
    const needsApi = () => !cliLogin() && !disabled();
    const address = () => !needsApi() ? "" : isCustom() ? url.value.trim() : official;
    // JSON omits undefined so a blank key cannot silently revoke an existing binding.
    const getMode = () => !needsApi() || isCustom() || key.value.trim() ? mode.value : undefined;
    function displayProvider() {
      url.readOnly = !isCustom();
      url.value = isCustom() || !needsApi() ? "" : official;
      byId(`${engine}-warning`).classList.toggle("hidden", !isCustom());
      if (codex) byId("codex-login-hint").classList.toggle("hidden", !cliLogin());
      mode.closest(".accordion-panel").querySelectorAll("[data-provider-api]")
        .forEach(node => node.classList.toggle("hidden", !needsApi()));
      url.disabled = key.disabled = !needsApi();
    }
    function renderSummary() {
      updateCredentialsHint();
      const value = model.value.trim() || model.defaultValue;
      const label = t("provider.summary", { model: value && value !== "default" ? value : t("provider.default"), effort: effort.value });
      const badge = disabled() ? t("provider.disable") : cliLogin() ? t("provider.login") : !error.textContent && key.value.trim() ? t("provider.configured") : error.textContent ? t("provider.incomplete") : "";
      summary.textContent = [badge, label].filter(Boolean).join(" · ");
      summary.classList.toggle("is-configured", Boolean(key.value.trim() && !error.textContent));
    }
    function validate(test = false) {
      const base = address();
      const secret = key.value.trim();
      let urlError = "";
      let keyError = "";
      if (base) {
        try {
          const parsed = new URL(base);
          const local = ["127.0.0.1", "[::1]", "localhost"].includes(parsed.hostname);
          if (parsed.username || parsed.password || /[\s?#\\@%]/.test(base) ||
              !(parsed.protocol === "https:" || (!test && parsed.protocol === "http:" && local))) {
            urlError = t("provider.invalid_url");
          }
          if (isCustom() && engines.some(k => new URL(byId(`${k}-provider`).dataset.official).hostname === parsed.hostname)) {
            urlError = t(`provider.${engine}_credentials`);
          }
        } catch (_) { urlError = t("provider.urlInvalid"); }
      }
      if (!base && (secret || test || isCustom())) urlError = t("provider.urlRequired", { engine: name });
      if (secret && /[^\x21-\x7e]/.test(secret)) keyError = t("provider.invalid_key");
      if (secret && keyFor !== base) keyError = t("provider.cleared");
      if (!secret && (isCustom() || test)) {
        keyError = t(test ? "provider.probePair" : endpointChanged ? "provider.cleared" : "provider.keyRequired", { engine: name });
      }
      url.setAttribute("aria-invalid", String(Boolean(urlError)));
      key.setAttribute("aria-invalid", String(Boolean(keyError && !urlError)));
      showError(error, urlError || keyError);
      renderSummary();
      return !urlError && !keyError;
    }
    function renderCapabilities() {
      const selected = model.value.trim() || model.defaultValue;
      picker.value = Array.from(picker.options).some(opt => opt.value === selected) ? selected : "";
      if (!details) { showError(caps, ""); return; }
      const info = details.get(selected);
      if (!info) { showError(caps, t("provider.unknown")); return; }
      const answer = (value) => t(value === true ? "provider.yes" : value === false ? "provider.no" : "common.unknown");
      const count = (value) => Number.isSafeInteger(value) && value > 0 ? value.toLocaleString(lang) : t("common.unknown");
      let context = count(info.context_window);
      if (info.max_context_window && info.max_context_window !== info.context_window) {
        context = t("provider.limit", { context, max: count(info.max_context_window) });
      }
      if (info.max_input_tokens) context = t("provider.maxInput", { context, max: count(info.max_input_tokens) });
      showError(caps, t("provider.capabilities", { context, input: answer(info.image_input), output: answer(info.image_generation), tools: answer(info.tools) }));
    }
    function rebuildPicker(fetched = []) {
      const catalog = new Set(fetched);
      const ids = new Set([...catalog, ...defaults]);
      picker.replaceChildren(new Option(t("provider.pick"), ""));
      presets.replaceChildren();
      for (const id of ids) {
        if (!id) continue;
        picker.add(new Option(t(catalog.has(id) ? "provider.fromList" : "provider.preset", { id }), id));
        presets.append(new Option("", id));
      }
      renderCapabilities();
    }
    function clearProbe() {
      generation++;
      showError(result, "");
      if (details) { details = null; rebuildPicker(); }
    }
    function resetKey() {
      clearProbe();
      key.value = keyFor = "";
      maskSecret(key);
    }
    function changeAddress() {
      if (key.value) endpointChanged = true;
      resetKey();
      validate();
    }
    mode.addEventListener("change", () => {
      displayProvider();
      changeAddress();
      if (isCustom()) url.focus();
      updateGate();
    });
    url.addEventListener("input", changeAddress);
    key.addEventListener("input", () => {
      keyFor = address();
      endpointChanged = false;
      clearProbe();
      validate();
      updateGate();
    });
    model.addEventListener("input", () => { renderCapabilities(); renderSummary(); });
    effort.addEventListener("change", renderSummary);
    picker.addEventListener("change", () => {
      if (picker.value) { model.value = picker.value; renderCapabilities(); renderSummary(); }
    });
    probe.addEventListener("click", async () => {
      clearProbe();
      if (!validate(true)) {
        (url.getAttribute("aria-invalid") === "true" ? url : key).focus();
        return;
      }
      const current = generation;
      probe.disabled = true;
      probe.textContent = t("provider.testing");
      try {
        const data = await post("/api/provider/models", { engine, base_url: address(), api_key: key.value.trim(), auth_mode: getMode() });
        if (generation !== current) return;
        if (!data.ok) {
          const message = data.code?.startsWith("provider.") && has(data.code) ? t(data.code, data.params) : providerError(data.error);
          throw new Error(message);
        }
        const models = Array.isArray(data.models) ? data.models : [];
        details = new Map((data.items || []).map(item => [item.id, item.capabilities]));
        rebuildPicker(models);
        result.className = "probe-status wide is-ok";
        result.textContent = models.length ? t("provider.results", { count: models.length, ms: data.latency_ms }) : t("provider.empty");
      } catch (exc) {
        if (generation !== current) return;
        result.className = "probe-status wide is-error";
        result.textContent = exc.message;
      } finally {
        probe.disabled = false;
        probe.textContent = t("provider.test");
      }
    });
    providers[engine] = {
      validate, resetKey, getMode,
      applyDefaults(settings) {
        model.defaultValue = settings.model;
        if (!edited.has(model.id) && !edited.has(picker.id)) model.value = settings.model;
        updateDefault(effort, codex ? settings.reasoning_effort : settings.effort);
        if (codex) {
          const custom = byId("custom-plan");
          const plan = byId("plan-effort");
          const keep = custom.checked;
          custom.defaultChecked = settings.plan_reasoning_effort !== settings.reasoning_effort;
          custom.checked = edited.has(custom.id) || edited.has(plan.id) ? keep : custom.defaultChecked;
          updateDefault(plan, settings.plan_reasoning_effort);
          if (!custom.checked) plan.value = effort.value;
          byId("plan-row").classList.toggle("hidden", !custom.checked);
        }
        renderCapabilities();
        renderSummary();
      },
      values() {
        const prefix = codex ? "" : "claude_";
        const auth = getMode();
        const sendKey = auth === "custom" || auth === "official";
        return {
          [`${engine}_auth_mode`]: auth,
          [`${prefix}base_url`]: sendKey ? address() : "",
          [`${prefix}api_key`]: sendKey ? key.value.trim() : "",
          [`${prefix}model`]: model.value.trim(),
          [codex ? "reasoning_effort" : "claude_effort"]: effort.value,
        };
      },
      reset() {
        resetKey();
        endpointChanged = false;
        displayProvider();
        validate();
        rebuildPicker();
      },
    };
    rebuildPicker();
    renderSummary();
  }
  byId("custom-plan").addEventListener("change", (event) => {
    byId("plan-row").classList.toggle("hidden", !event.target.checked);
  });
  byId("effort").addEventListener("change", () => {
    if (!byId("custom-plan").checked) byId("plan-effort").value = byId("effort").value;
  });
  async function copyText(text, control, label) {
    if (!text) return;
    let copied = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (_) {
      const field = el("textarea", "", "sr-only");
      try {
        field.value = text;
        field.readOnly = true;
        document.body.append(field);
        field.select();
        copied = document.execCommand("copy");
      } catch (_) { /* Keep a manual copy path for restricted browsers. */ }
      finally { field.remove(); control.focus(); }
    }
    control.textContent = t(copied ? "common.copied" : "common.manualCopy");
    clearTimeout(control._timer);
    control._timer = setTimeout(() => { control.textContent = label; }, 1800);
  }
  const migrate = byId("copy-migrate-command");
  migrate.addEventListener("click", async () => {
    if (await confirmAction(t("home.migrationConfirm"), t("home.migrationRisk"), t("home.copyMigration"))) {
      await copyText(byId("migrate-command").textContent, migrate, t("home.copyMigration"));
    }
  });

  // GET only restores the current state. Only the CSRF-protected POST advances polling.
  const token = byId("bot-token");
  const verify = byId("verify-bot");
  const botBox = byId("bot-status");
  const botBadge = byId("step1-badge");
  const generate = byId("generate");
  function updateGate() {
    const blocked = form.dataset.review.split(",").some(engine => providers[engine]?.getMode() && providers[engine].getMode() !== "unconfigured");
    const reason = blocked ? "common.review" : form.dataset.releaseReady !== "true" ? "home.needsRelease"
      : state.deploymentId ? "home.used" : !state.bound ? "home.gate" : "";
    generate.disabled = state.busy || Boolean(reason);
    showError(byId("generate-hint"), reason ? t(reason) : "");
    updateCredentialsHint();
  }
  const templateVersion = byId("template-version");
  function syncDefaults(data) {
    if (Number(data.manifest_version) <= Number(templateVersion.dataset.version)) return;
    for (const engine of engines) providers[engine].applyDefaults(data[engine]);
    const review = data.review_required || [];
    form.dataset.review = review.join(",");
    byId("template-review").classList.toggle("hidden", !review.length);
    byId("template-review").querySelector("span").textContent = t("home.review", { engines: review.join(", ") });
    templateVersion.dataset.version = String(data.manifest_version);
    templateVersion.textContent = `${t("home.manifest", { version: data.manifest_version })} ↗`;
    updateGate();
  }
  window.center.templateUpdates?.addEventListener("message", (event) => {
    if (event.data !== "published") return;
    api("/api/config/defaults").then(syncDefaults).catch((error) => showError(byId("form-error"), error.message));
  });
  function stopBinding() {
    clearTimeout(state.bindingTimer);
    state.bindingSeq++;
    state.bound = false;
    state.boundBot = null;
    state.boundUser = null;
    state.verifiedToken = false;
    updateGate();
  }
  function botMessage(text, mode = "waiting", badge = "bot.pending") {
    botBox.className = `status-box is-${mode}`;
    botBox.replaceChildren(el("p", text));
    setBadge(botBadge, t(badge), `pill pill-${mode === "error" ? "danger" : "neutral"}`);
  }
  function renderBound(data) {
    state.bound = true;
    state.boundBot = data.bot.id;
    state.boundUser = data.user_id;
    clearTimeout(state.bindingTimer);
    botBox.className = "status-box is-success";
    const meta = el("div", "", "bot-meta mono");
    meta.append(el("span", t("bot.user", { id: data.user_id })), el("span", t("bot.chat", { id: data.chat_id })));
    botBox.replaceChildren(el("strong", t("bot.owner", { username: data.bot.username })), meta);
    setBadge(botBadge, t("bot.bound"), "pill pill-success");
    updateGate();
  }
  function renderWaiting(data, seq) {
    const username = data.bot?.username;
    if (!/^[a-zA-Z0-9_]{1,32}$/.test(username) || !/^\/start [A-Za-z0-9_-]{1,64}$/.test(data.start_command || "")) {
      throw new Error(t("bot.expired"));
    }
    const target = `https://t.me/${username}?start=${data.start_command.split(" ")[1]}`;
    // Preserve focus and the user's expanded state on unchanged poll responses.
    if (byId("bot-start-link")?.href === target) return;
    botBox.className = "status-box is-waiting";
    const actions = el("div", "", "actions");
    const link = el("a", t("bot.link"), "button-link button-primary");
    link.id = "bot-start-link";
    link.href = target;
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    const copy = button("copy-start-cmd", t("bot.copy"), async () => {
      if (await confirmAction(t("bot.startCopy"), t("bot.startRisk"), t("common.copy")) && seq === state.bindingSeq && !state.bound) {
        await copyText(data.start_command, copy, t("bot.copy"));
      }
    });
    actions.append(link, copy);
    const details = el("details", "");
    details.append(el("summary", t("bot.code")));
    details.addEventListener("toggle", () => {
      if (details.open) details.append(el("code", data.start_command, "command-box"));
      else details.querySelector("code")?.remove();
    });
    botBox.replaceChildren(el("strong", t("bot.start", { username })), el("p", t("bot.startHelp")), actions, details);
    setBadge(botBadge, t("bot.waiting"), "pill pill-warning");
  }
  async function readBinding(seq, poll = false) {
    if (seq !== state.bindingSeq) return;
    try {
      const data = await (poll ? post("/api/telegram/bind") : api("/api/telegram/bind"));
      if (seq !== state.bindingSeq) return;
      if (data.confirmation_required) {
        botMessage(t("bot.stale"), "waiting", "bot.reverify");
      } else if (data.bound) {
        renderBound(data);
      } else if (data.verified) {
        renderWaiting(data, seq);
        state.bindingTimer = setTimeout(() => readBinding(seq, true), 1800);
      } else if (poll) {
        stopBinding();
        botMessage(t("bot.expired"), "error", "bot.reverify");
      } else {
        botBox.className = "status-box hidden";
        botBox.replaceChildren();
        setBadge(botBadge, t("bot.pending"), "pill pill-neutral");
      }
    } catch (exc) {
      if (seq !== state.bindingSeq) return;
      botMessage(exc.message, "error", "bot.failed");
      botBox.append(button("retry-binding", t("common.retry"), () => { stopBinding(); readBinding(state.bindingSeq); }));
    }
  }
  verify.addEventListener("click", async () => {
    if (verify.disabled) return;
    stopBinding();
    if (!token.value.trim()) {
      botMessage(t("bot.missing"), "error", "bot.failed");
      token.focus();
      return;
    }
    const seq = state.bindingSeq;
    maskSecret(token);
    token.readOnly = true;
    verify.disabled = true;
    botMessage(t("bot.checking"));
    try {
      let data = await post("/api/telegram/verify", { bot_token: token.value.trim() });
      if (seq !== state.bindingSeq) return;
      if (data.confirmation_required || data.webhook_active) {
        const expiry = data.confirmation_expires_at;
        if (!data.confirmation_token || !Number.isFinite(expiry)) throw new Error(t("bot.stale"));
        const confirmed = await confirmAction(t("bot.webhookTitle", { username: data.bot.username }),
          [t("bot.webhookBody"), t("bot.until", { time: formatTimestamp(expiry) })].join("\n\n"), t("bot.takeover"));
        if (!confirmed) {
          botMessage(t("bot.cancelled"), "waiting", "bot.reverify");
          return;
        }
        if (seq !== state.bindingSeq || Date.now() >= expiry * 1000) throw new Error(t("bot.stale"));
        data = await post("/api/telegram/confirm-webhook", { bot_id: data.bot.id, confirmation_token: data.confirmation_token });
        if (seq !== state.bindingSeq || !data.webhook_removed) throw new Error(t("bot.stale"));
      }
      state.verifiedToken = true;
      renderWaiting(data, seq);
      await readBinding(seq, true);
    } catch (exc) {
      if (seq === state.bindingSeq) botMessage(exc.message, "error", "bot.failed");
    } finally {
      token.readOnly = false;
      verify.disabled = false;
    }
  });
  token.addEventListener("input", () => {
    const needsVerification = state.verifiedToken || state.bound || Boolean(byId("bot-start-link"));
    stopBinding();
    if (needsVerification) botMessage(t("bot.changed"), "waiting", "bot.reverify");
  });
  token.addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); verify.click(); }
  });

  const MAX_PROMPT_BYTES = 128 * 1024;
  const instructions = byId("codex-pre-instructions");
  const enabled = byId("codex-prompt-enabled");
  const loaded = byId("codex-prompt-file-status");
  const promptError = byId("codex-prompt-error");
  let uploadedPrompt = null;
  let uploadSeq = 0;
  // Textarea values normalize CRLF. Retain the exact uploaded bytes until edited.
  function codexPromptText() { return uploadedPrompt ?? instructions.value; }
  function countPrompt() {
    const text = codexPromptText();
    const chars = Array.from(text).length;
    const bytes = new TextEncoder().encode(text).length;
    byId("codex-prompt-count").textContent = t("prompt.count", { chars, bytes, limit: MAX_PROMPT_BYTES });
    byId("step-4-summary").textContent = enabled.checked
      ? chars ? t("prompt.enabled", { count: chars }) : t("prompt.empty")
      : t(chars ? "prompt.draft" : "prompt.disabled");
    if (bytes > MAX_PROMPT_BYTES) showError(promptError, t("prompt.large"));
    return bytes <= MAX_PROMPT_BYTES;
  }
  instructions.addEventListener("input", () => {
    uploadedPrompt = null;
    uploadSeq++;
    showError(loaded, "");
    showError(promptError, "");
    countPrompt();
  });
  enabled.addEventListener("change", countPrompt);
  async function handlePromptFile(file) {
    const seq = ++uploadSeq;
    showError(promptError, "");
    if (!file) return;
    if (!/\.(txt|md)$/i.test(file.name) || file.size > MAX_PROMPT_BYTES) return showError(promptError, t("prompt.invalid"));
    try {
      const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(await file.arrayBuffer());
      if (seq !== uploadSeq) return;
      if (!text || text === "\ufeff") return showError(promptError, t("prompt.blank"));
      if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(text)) return showError(promptError, t("prompt.control"));
      uploadedPrompt = text;
      instructions.value = text;
      enabled.checked = true;
      state.dirty = true;
      countPrompt();
      showError(loaded, t("prompt.loaded", { name: file.name, size: file.size }));
    } catch (_) { if (seq === uploadSeq) showError(promptError, t("prompt.read")); }
  }
  byId("codex-prompt-file").addEventListener("change", (event) => {
    handlePromptFile(event.target.files[0]);
    event.target.value = "";
  });
  const dropzone = byId("codex-prompt-dropzone");
  for (const type of ["dragenter", "dragover", "dragleave", "dragend", "drop"]) {
    dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.toggle("is-dragover", ["dragenter", "dragover"].includes(type));
      if (type === "drop") handlePromptFile(event.dataTransfer?.files[0]);
    });
  }
  // An installer command lives only in this tab, and is purged after claim or expiry.
  const deployment = byId("deployment");
  const command = byId("command");
  const reveal = byId("show-command");
  const review = byId("review-command");
  const preview = byId("installer-source");
  const copy = byId("copy-command");
  function hideCommand() {
    command.textContent = t("deploy.hidden");
    reveal.setAttribute("aria-pressed", "false");
    reveal.textContent = t("deploy.reveal");
  }
  function hidePreview() {
    preview.textContent = "";
    preview.classList.add("hidden");
    review.setAttribute("aria-expanded", "false");
  }
  function purgeCommand() {
    clearTimeout(state.expiryTimer);
    state.command = "";
    hideCommand();
    hidePreview();
    byId("install-controls").classList.add("hidden");
  }
  function validCommand() {
    if (!state.command || Date.now() >= state.expiresAt * 1000) {
      purgeCommand();
      return false;
    }
    return true;
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { hideCommand(); hidePreview(); }
    else if (state.command) validCommand();
  });
  reveal.addEventListener("click", () => {
    if (!validCommand() || reveal.getAttribute("aria-pressed") === "true") { hideCommand(); return; }
    command.textContent = state.command;
    reveal.setAttribute("aria-pressed", "true");
    reveal.textContent = t("deploy.hide");
  });
  copy.addEventListener("click", async () => {
    const id = state.deploymentId;
    if (validCommand() && await confirmAction(t("deploy.copyTitle"), t("deploy.claimUntil", { time: formatTimestamp(state.expiresAt) }), t("deploy.copy"))
        && state.deploymentId === id && validCommand()) {
      await copyText(state.command, copy, t("deploy.copy"));
    }
  });
  review.addEventListener("click", async () => {
    if (review.getAttribute("aria-expanded") === "true") { hidePreview(); return; }
    if (!validCommand()) return;
    const id = state.deploymentId;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    review.disabled = true;
    try {
      const match = state.command.match(/\/i\/([a-zA-Z0-9_-]{43})(?=[\s'"]|$)/);
      if (!match) throw new Error();
      const response = await fetch(`${document.documentElement.dataset.prefix}/i/${match[1]}`, {
        credentials: "omit", cache: "no-store", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const bytes = await response.arrayBuffer();
      if (state.installerHash) {
        if (!globalThis.crypto?.subtle) throw new Error(t("deploy.reviewCrypto"));
        const digest = await crypto.subtle.digest("SHA-256", bytes);
        const hex = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
        if (hex !== state.installerHash) throw new Error(t("deploy.reviewMismatch"));
      }
      const script = new TextDecoder().decode(bytes).replaceAll(match[1], "[REDACTED]");
      if (id !== state.deploymentId || !validCommand() || document.hidden) return;
      preview.textContent = [t("deploy.reviewHint"), script].join("\n\n");
    } catch (exc) {
      if (id !== state.deploymentId || !state.command) return;
      const reason = [t("deploy.reviewMismatch"), t("deploy.reviewCrypto")].includes(exc.message) ? exc.message : t("deploy.reviewError");
      preview.textContent = reason;
      if (reason === t("deploy.reviewMismatch")) {
        hideCommand();
        reveal.disabled = copy.disabled = true;
      }
    } finally {
      clearTimeout(timeout);
      review.disabled = false;
    }
    preview.classList.remove("hidden");
    review.setAttribute("aria-expanded", "true");
    preview.focus();
  });
  function showExpiry() {
    if (state.command) byId("deployment-expiry").textContent = t("deploy.expires", { time: formatTimestamp(state.expiresAt) });
  }
  document.addEventListener("zonechange", showExpiry);
  function reportText(text) {
    return typeof text === "string" && text.startsWith("install.") && has(text) ? t(text) : text;
  }
  function stageText(stage) { return has(`stage.${stage}`) ? t(`stage.${stage}`) : stage; }
  function renderProgress(data) {
    byId("home-title").textContent = t("deploy.progress");
    byId("home-intro").textContent = t("home.reporting");
    byId("history-link").classList.remove("hidden");
    const status = data.status === "WAITING" && Date.now() >= data.expires_at * 1000 ? "EXPIRED" : data.status;
    if (status !== "WAITING") purgeCommand();
    setBadge(byId("deployment-state"), statusLabel("deploy", status), statusPillClass(status));
    const bar = byId("deploy-progress");
    if (status === "CLAIMED") bar.removeAttribute("value");
    else bar.value = status === "SUCCESS" ? 100 : 0;
    const text = { WAITING: "deploy.wait", FAILED: "deploy.check", SUCCESS: "deploy.done", EXPIRED: "deploy.expired" }[status];
    byId("deployment-next").textContent = status === "WAITING" && !state.command ? t("deploy.historyWait") : text ? t(text) : "";
    const items = (data.progress || []).map(item => el("li", [stageText(item.stage), reportText(item.detail)].filter(Boolean).join(" · ")));
    byId("progress-list").replaceChildren(...items);
    showError(byId("deployment-error"), reportText(data.error) || "");
    return status;
  }
  async function pollDeployment(id) {
    if (state.deploymentId !== id) return;
    try {
      const data = await api(`/api/deployments/${encodeURIComponent(id)}`);
      if (state.deploymentId !== id) return;
      const status = renderProgress(data);
      if (state.lastStatus !== status) {
        state.lastStatus = status;
        refreshRecentDeployments();
      }
      if (["SUCCESS", "FAILED", "EXPIRED"].includes(status)) return;
    } catch (exc) {
      if (state.deploymentId !== id) return;
      showError(byId("deployment-error"), exc.message);
      if (!byId("session-error").classList.contains("hidden")) return;
    }
    state.deploymentTimer = setTimeout(() => pollDeployment(id), 2000);
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (generate.disabled || state.busy || state.openingHistory || !state.bound || state.deploymentId) return;
    showError(byId("form-error"), "");
    for (const engine of engines) {
      if (!providers[engine].validate()) {
        const id = engine === "codex" ? "step-2" : "step-3";
        expand(id, true);
        byId(`panel-${id}`).querySelector('[aria-invalid="true"]')?.focus();
        return;
      }
    }
    if (!countPrompt()) { expand("step-4", true); instructions.focus(); return; }
    state.busy = true;
    form.inert = true;
    updateGate();
    generate.textContent = t("home.saving");
    try {
      const disabledEngines = enginesWithMode("unconfigured");
      if (disabledEngines && !await confirmAction(t("deploy.disableTitle", { engines: disabledEngines }),
        t("deploy.disableBody"), t("deploy.disableConfirm"))) return;
      // Recheck both even when notifications are unavailable or this tab was suspended.
      const reviewedVersion = templateVersion.dataset.version;
      const [latest, settings] = await Promise.all([api("/api/telegram/bind"), api("/api/config/defaults")]);
      syncDefaults(settings);
      if (templateVersion.dataset.version !== reviewedVersion) {
        showError(byId("form-error"), t("home.templateChanged"));
        return;
      }
      if (!latest.bound || latest.bot.id !== state.boundBot || latest.user_id !== state.boundUser) {
        stopBinding();
        botMessage(t("bot.linkFailed"), "error", "bot.reverify");
        return;
      }
      const data = await post("/api/deployments", {
        ...providers.codex.values(), ...providers.claude.values(), execution_mode: "workspace",
        expected_bot_id: state.boundBot, expected_user_id: state.boundUser,
        plan_reasoning_effort: byId("custom-plan").checked ? byId("plan-effort").value : null,
        codex_pre_instructions_enabled: enabled.checked,
        codex_pre_instructions: codexPromptText(),
      });
      if (!data.command || !data.id || !Number.isFinite(data.expires_at)) throw new Error(t("error.badData"));
      for (const engine of engines) providers[engine].resetKey();
      byId("bot-token").value = "";
      maskSecret(token);
      state.verifiedToken = false;
      instructions.value = "";
      uploadedPrompt = null;
      uploadSeq++;
      showError(loaded, "");
      state.dirty = false;
      state.deploymentId = data.id;
      state.lastStatus = "";
      state.command = data.command;
      state.installerHash = data.installer_sha256 || "";
      reveal.disabled = copy.disabled = false;
      showError(byId("installer-hash"), state.installerHash ? `${t("deploy.reviewHash")} ${state.installerHash}` : "");
      state.expiresAt = data.expires_at;
      state.expiryTimer = setTimeout(purgeCommand, Math.max(0, data.expires_at * 1000 - Date.now()));
      byId("new-deployment-btn").textContent = t("deploy.new");
      byId("deployment-id").textContent = `#${data.id}`;
      byId("install-controls").classList.remove("hidden");
      showExpiry();
      renderProgress({ ...data, status: "WAITING" });
      form.classList.add("hidden");
      deployment.classList.remove("hidden");
      deployment.focus();
      pollDeployment(data.id);
    } catch (exc) {
      showError(byId("form-error"), exc.message);
      refreshRecentDeployments();
    } finally {
      form.inert = false;
      state.busy = false;
      generate.textContent = t("home.install");
      updateGate();
    }
  });
  byId("new-deployment-btn").addEventListener("click", async () => {
    if (state.command && !await confirmAction(t("deploy.discard"), t("deploy.discardHint"), t("deploy.new"))) return;
    clearTimeout(state.deploymentTimer);
    purgeCommand();
    state.deploymentId = null;
    byId("home-title").textContent = t("home.title");
    byId("home-intro").textContent = t("home.returning");
    deployment.classList.add("hidden");
    form.classList.remove("hidden");
    if (state.viewingHistory) {
      state.viewingHistory = false;
      updateGate();
      token.focus();
      return;
    }
    stopBinding();
    form.reset();
    edited.clear();
    for (const engine of engines) providers[engine].reset();
    for (const num of [2, 3, 4]) expand(`step-${num}`, false);
    byId("plan-row").classList.toggle("hidden", !byId("custom-plan").checked);
    showError(promptError, "");
    showError(byId("form-error"), "");
    countPrompt();
    token.focus();
    await readBinding(state.bindingSeq);
  });
  const history = byId("component-history-select");
  const rollback = byId("component-rollback-btn");
  const check = byId("component-check-btn");
  const feedback = byId("component-feedback");
  const confirmation = byId("component-rollback-confirm");
  function componentFeedback(text, error = false) {
    feedback.classList.toggle("is-error", error);
    showError(feedback, text);
  }
  function syncRollback() {
    const target = state.componentHistory.find(item => item.id === history.value);
    const noTarget = !target || !state.componentHistory.some(item => !item.is_active);
    rollback.disabled = state.componentBusy || noTarget || target.is_active;
    const hint = noTarget ? t("component.noTarget") : target.is_active ? t("component.activeHint") : "";
    showError(byId("component-rollback-hint"), hint);
  }
  function busyComponents(busy) {
    state.componentBusy = busy;
    check.disabled = history.disabled = busy;
    syncRollback();
  }
  function renderAlert(alert) {
    byId("component-alert").classList.toggle("hidden", !alert);
    if (!alert) return;
    const invalid = alert.status === "SIGNATURE_INVALID";
    byId("component-alert-title").textContent = t(invalid ? "component.invalidSig" : alert.status === "BLOCKED" ? "component.blocked" : "component.failed");
    byId("component-alert-summary").textContent = t(invalid ? "component.invalidHelp" : "component.failedHelp");
    const codex = alert.candidate_codex_version;
    const claude = alert.candidate_claude_version;
    showError(byId("component-alert-candidates"), codex || claude ? t("component.candidates", { codex: codex || "—", claude: claude || "—" }) : "");
    const checks = (alert.checks || []).filter(item => item?.passed === false);
    byId("component-alert-checks").replaceChildren(...checks.map(item => {
      const li = el("li", "");
      li.append(el("code", item.name));
      const flags = String(item.detail || "").match(/--[a-z][a-z0-9-]*/gi);
      if (flags) li.append(el("p", t("component.missingFlags", { flags: flags.join(", ") })));
      return li;
    }));
  }
  async function refreshComponents() {
    const data = await api("/api/components/status");
    const { current, latest_job: job } = data;
    byId("component-codex-version").textContent = [current.codex_version, current.codex_cli_version !== current.codex_version && current.codex_cli_version].filter(Boolean).join(" / ") || t("component.unpublished");
    byId("component-claude-version").textContent = current.claude_version || t("component.unpublished");
    byId("component-release-id").textContent = current.release_id || t("component.unpublished");
    byId("component-sha-hint").textContent = current.manifest_sha256 || "—";
    const signed = current.manifest_present && current.signature_valid;
    byId("component-init").classList.toggle("hidden", Boolean(current.manifest_present));
    setBadge(byId("component-sig-badge"),
      t(signed ? "component.verified" : current.manifest_present ? "component.invalidSig" : "component.unsigned"),
      signed ? "pill pill-success" : current.manifest_present ? "pill pill-danger" : "pill pill-warning");
    const last = byId("component-last-sync");
    if (job) {
      last.dataset.time = job.completed_at || job.created_at;
      last.textContent = formatTimestamp(last.dataset.time);
    } else { delete last.dataset.time; last.textContent = t("component.none"); }
    const code = job?.status || "IDLE";
    setBadge(byId("component-job-status"), statusLabel("job", code), statusPillClass(code));
    renderAlert(data.alert);
    state.componentHistory = data.history || [];
    history.replaceChildren(...state.componentHistory.map(item => {
      const option = new Option(t("component.versions", { codex: item.codex_version, claude: item.claude_version }), item.id, false, item.is_active);
      option.title = item.id;
      return option;
    }));
    if (!history.options.length) history.add(new Option(t("component.noHistory"), ""));
    syncRollback();
    return job;
  }
  function cancelRollback() {
    state.pendingRollbackId = "";
    confirmation.classList.add("hidden");
  }
  async function pollJob(id, action, attempts = 0) {
    try {
      const job = await api(`/api/components/jobs/${encodeURIComponent(id)}`);
      setBadge(byId("component-job-status"), statusLabel("job", job.status), statusPillClass(job.status));
      if (["PENDING", "RUNNING"].includes(job.status)) {
        if (attempts >= 180) {
          componentFeedback(t("component.long", { action }));
          busyComponents(false);
          return;
        }
        state.componentJobTimer = setTimeout(() => pollJob(id, action, attempts + 1), attempts < 2 ? 400 : 1000);
        return;
      }
      await refreshComponents();
      if (job.status === "SUCCEEDED") componentFeedback(t("component.finished", { action }));
      else if (job.status === "NO_UPDATE") componentFeedback(t("component.noUpdate"));
      else componentFeedback(t("component.jobFailed", { action }), true);
    } catch (exc) { componentFeedback(exc.message, true); }
    busyComponents(false);
  }
  async function runJob(releaseId = "") {
    if (state.componentBusy) return;
    clearTimeout(state.componentJobTimer);
    cancelRollback();
    busyComponents(true);
    componentFeedback(releaseId ? t("component.rolling", { id: releaseId }) : t("component.checking"));
    try {
      const data = releaseId ? await post("/api/components/rollback", { release_id: releaseId }) : await post("/api/components/check");
      await pollJob(data.job.id, t(releaseId ? "component.rollbackAction" : "component.checkAction"));
    } catch (exc) {
      busyComponents(false);
      componentFeedback(exc.message, true);
    }
  }
  history.addEventListener("change", () => { cancelRollback(); syncRollback(); });
  check.addEventListener("click", () => runJob());
  rollback.addEventListener("click", () => {
    const target = state.componentHistory.find(item => item.id === history.value);
    if (!target || target.is_active || state.componentBusy) return;
    state.pendingRollbackId = target.id;
    state.confirmUntil = Date.now() + 120000;
    byId("component-rollback-confirm-text").textContent = t("component.rollbackConfirm", { id: target.id, codex: target.codex_version, claude: target.claude_version });
    confirmation.classList.remove("hidden");
    byId("component-rollback-cancel-btn").focus();
  });
  byId("component-rollback-cancel-btn").addEventListener("click", () => { cancelRollback(); rollback.focus(); });
  byId("component-rollback-confirm-btn").addEventListener("click", () => {
    if (Date.now() >= state.confirmUntil) {
      cancelRollback();
      componentFeedback(t("common.confirmExpired"), true);
      return;
    }
    if (state.pendingRollbackId && state.pendingRollbackId === history.value) runJob(state.pendingRollbackId);
  });

  const recentList = byId("recent-deployments-list");
  function historyLink(id) {
    const link = el("button", `#${id}`, "mono feed-id");
    link.type = "button";
    link.dataset.deployment = id;
    link.setAttribute("aria-label", `${t("deploy.statusLink")} #${id}`);
    return link;
  }
  recentList.addEventListener("click", async (event) => {
    const id = event.target.closest("[data-deployment]")?.dataset.deployment;
    if (!id || state.busy || state.openingHistory) return;
    if (state.deploymentId === id) { deployment.focus(); return; }
    if (state.command && !await confirmAction(t("deploy.discard"), t("deploy.discardHint"), t("deploy.statusLink"))) return;
    state.openingHistory = true;
    try {
      showError(byId("history-error"), "");
      const data = await api(`/api/deployments/${encodeURIComponent(id)}`);
      if (state.busy) return;
      clearTimeout(state.deploymentTimer);
      purgeCommand();
      state.deploymentId = id;
      state.viewingHistory = true;
      state.lastStatus = data.status;
      updateGate();
      byId("deployment-id").textContent = `#${id}`;
      byId("new-deployment-btn").textContent = t("deploy.back");
      form.classList.add("hidden");
      deployment.classList.remove("hidden");
      deployment.focus();
      const status = renderProgress(data);
      if (["WAITING", "CLAIMED"].includes(status)) state.deploymentTimer = setTimeout(() => pollDeployment(id), 2000);
    } catch (error) {
      showError(byId("history-error"), error.message);
    } finally { state.openingHistory = false; }
  });
  let recentSeq = 0;
  async function refreshRecentDeployments() {
    const seq = ++recentSeq;
    const list = byId("recent-deployments-list");
    try {
      const data = await api("/api/deployments");
      if (seq !== recentSeq) return;
      const items = data.deployments.map(item => {
        const li = el("li", "", "deploy-feed-item");
        const head = el("div", "", "feed-item-head");
        const ids = el("div", "", "feed-item-ids");
        ids.append(historyLink(item.id), el("span", `v${item.gateway_version}`, "mono feed-ver"));
        if (item.legacy) ids.append(el("span", t("home.legacy"), "pill"));
        head.append(ids, el("span", statusLabel("deploy", item.status), statusPillClass(item.status)));
        const meta = el("div", "", "feed-item-meta");
        const time = el("time", formatTimestamp(item.created_at));
        time.dataset.time = item.created_at;
        meta.append(el("span", reportText(item.error_summary) || stageText(item.last_stage) || "", "feed-summary"), time);
        li.append(head, meta);
        return li;
      });
      if (!items.length) items.push(el("li", t("home.empty"), "feed-empty"));
      list.replaceChildren(...items);
    } catch (_) {
      if (!list.querySelector(".is-error")) list.prepend(el("li", t("home.stale"), "notice is-error"));
    }
  }
  countPrompt();
  updateGate();
  readBinding(state.bindingSeq);
  busyComponents(true);
  refreshComponents().then(job => {
    if (["PENDING", "RUNNING"].includes(job?.status)) {
      pollJob(job.id, t(job.action === "rollback" ? "component.rollbackAction" : "component.checkAction"));
    } else busyComponents(false);
  }).catch(exc => { busyComponents(false); componentFeedback(exc.message, true); });
})();
