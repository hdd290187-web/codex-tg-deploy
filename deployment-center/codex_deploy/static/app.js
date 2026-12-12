(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const byId = (id) => document.getElementById(id);

  const JOB_STATUS_LABELS = {
    IDLE: "空闲待命",
    NO_UPDATE: "已是最新",
    SUCCEEDED: "已同步",
    PENDING: "排队中",
    RUNNING: "巡检中",
    BLOCKED: "已拦截",
    FAILED: "检查失败",
    SIGNATURE_INVALID: "签名异常",
  };

  const DEPLOY_STATUS_LABELS = {
    WAITING: "待领取",
    CLAIMED: "安装中",
    SUCCESS: "部署成功",
    FAILED: "部署失败",
    EXPIRED: "已过期",
  };

  const STAGE_NAMES = {
    CLAIMED: "已领取配置",
    SYSTEM: "系统检测",
    DEPENDENCIES: "系统依赖",
    CODEX_BACKUP: "备份现有配置",
    RELEASE: "验证 Gateway Release",
    COMPONENTS: "验证组件清单",
    GATEWAY: "安装 Gateway",
    CODEX_CLI: "安装 Codex CLI",
    CLAUDE_CLI: "安装 Claude Code CLI",
    CODEX_PROMPT: "Codex 前置指令",
    CONFIG: "写入配置",
    SYSTEMD: "启动 systemd",
    TELEGRAM: "Telegram 检查",
    CODEX: "Codex 自检",
    CLAUDE: "Claude 自检",
    SUCCESS: "部署完成",
    FAILED: "部署失败",
  };

  const TOTAL_INSTALL_STAGES = 15;
  const MAX_PROMPT_BYTES = 131072;

  const state = {
    bound: false,
    verifiedToken: "",
    bindingTimer: null,
    deploymentTimer: null,
    deploymentId: null,
    deploymentActive: false,
    componentJobTimer: null,
    componentBusy: false,
    componentHistory: [],
    pendingRollbackId: "",
    defaults: {
      codex: {
        model: byId("model")?.value || "",
        reasoning_effort: byId("effort")?.value || "",
        plan_reasoning_effort: byId("plan-effort")?.value || "",
        presets: Array.from(document.querySelectorAll("#codex-model-presets option"), option => option.value),
      },
      claude: {
        model: byId("claude-model") ? byId("claude-model").value : "sonnet",
        effort: byId("claude-effort") ? byId("claude-effort").value : "high",
        presets: ["sonnet", "opus", "opus[1m]", "sonnet[1m]", "haiku"],
      },
    },
    fetchedModels: {
      codex: [],
      claude: [],
    },
    modelDetails: { codex: null, claude: null },
    probeGeneration: { codex: 0, claude: 0 },
  };

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.method && options.method !== "GET") {
      headers["X-CSRF-Token"] = csrf;
    }
    if (options.body) {
      headers["Content-Type"] = "application/json";
    }
    const response = await fetch(`${prefix}${path}`, { ...options, headers });
    let data;
    try {
      data = await response.json();
    } catch (_) {
      data = {};
    }
    if (response.status === 401) {
      location.reload();
      throw new Error("会话已过期");
    }
    if (!response.ok) {
      const detail = Array.isArray(data.detail)
        ? data.detail.map((item) => item.msg).join("；")
        : data.detail;
      throw new Error(detail || `请求失败 (${response.status})`);
    }
    return data;
  }

  function formatTimestamp(ts) {
    if (!ts) return "--";
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return String(ts);
    return new Date(num * 1000).toLocaleString("zh-CN", { hour12: false });
  }

  function formatIsoOrTimestamp(value) {
    if (value === null || value === undefined || value === "") return "尚未巡检";
    if (typeof value === "number") return formatTimestamp(value);
    const parsed = Date.parse(String(value));
    if (!Number.isNaN(parsed)) return new Date(parsed).toLocaleString("zh-CN", { hour12: false });
    return String(value);
  }

  function translateJobStatus(status) {
    const upper = String(status || "IDLE").toUpperCase();
    return JOB_STATUS_LABELS[upper] || "状态异常";
  }

  function translateDeployStatus(status) {
    const upper = String(status || "").toUpperCase();
    return DEPLOY_STATUS_LABELS[upper] || "未知状态";
  }

  function statusPillClass(status) {
    const upper = String(status || "").toUpperCase();
    if (["SUCCESS", "SUCCEEDED", "NO_UPDATE"].includes(upper)) return "pill pill-success";
    if (["FAILED", "EXPIRED", "BLOCKED", "SIGNATURE_INVALID"].includes(upper)) return "pill pill-danger";
    if (["WAITING", "CLAIMED", "PENDING", "RUNNING"].includes(upper)) return "pill pill-warning";
    return "pill pill-neutral";
  }

  function setInlineError(el, message) {
    if (!el) return;
    const text = String(message || "").trim();
    el.textContent = text;
    el.classList.toggle("hidden", !text);
  }

  /* Password show/hide toggles */
  document.querySelectorAll(".input-eye-btn[data-target]").forEach((btn) => {
    const target = byId(btn.dataset.target);
    if (!target) return;
    const baseName = btn.getAttribute("aria-label") || "显示内容";
    const hideLabel = baseName.replace(/^显示/, "隐藏");
    btn.addEventListener("click", () => {
      const showing = target.type === "text";
      target.type = showing ? "password" : "text";
      btn.classList.toggle("is-visible", !showing);
      btn.setAttribute("aria-pressed", showing ? "false" : "true");
      btn.setAttribute("aria-label", showing ? baseName : hideLabel);
      target.focus();
    });
  });

  /* Collapsible optional steps */
  function setAccordionExpanded(stepNum, expanded) {
    const trigger = byId(`toggle-step-${stepNum}`);
    const panel = byId(`panel-step-${stepNum}`);
    if (!trigger || !panel) return;
    trigger.setAttribute("aria-expanded", expanded ? "true" : "false");
    panel.classList.toggle("hidden", !expanded);
  }

  [2, 3, 4].forEach((stepNum) => {
    const trigger = byId(`toggle-step-${stepNum}`);
    if (!trigger) return;
    trigger.addEventListener("click", () => {
      const currentlyOpen = trigger.getAttribute("aria-expanded") === "true";
      setAccordionExpanded(stepNum, !currentlyOpen);
    });
  });

  /* Accordion summaries & model preset pickers */
  function updateStep2Summary() {
    const summaryEl = byId("step-2-summary");
    if (!summaryEl) return;
    const baseUrl = byId("base-url").value.trim();
    const apiKey = byId("api-key").value.trim();
    const model = byId("model").value.trim() || state.defaults.codex.model;
    const effort = byId("effort").value || state.defaults.codex.reasoning_effort;
    const hasRelay = Boolean(baseUrl || apiKey);
    const modifiedModel =
      model !== state.defaults.codex.model ||
      effort !== state.defaults.codex.reasoning_effort ||
      byId("custom-plan").checked;
    if (hasRelay) {
      summaryEl.textContent = `已配置中转站 · ${model} / ${effort}`;
      summaryEl.classList.add("is-configured");
    } else if (modifiedModel) {
      summaryEl.textContent = `自定义参数 · ${model} / ${effort}`;
      summaryEl.classList.add("is-configured");
    } else {
      summaryEl.textContent = `默认继承模板 · ${model} / ${effort}`;
      summaryEl.classList.remove("is-configured");
    }
  }

  function updateStep3Summary() {
    const summaryEl = byId("step-3-summary");
    if (!summaryEl) return;
    const baseUrl = byId("claude-base-url").value.trim();
    const apiKey = byId("claude-api-key").value.trim();
    const model = byId("claude-model").value.trim() || state.defaults.claude.model;
    const effort = byId("claude-effort").value || state.defaults.claude.effort;
    const hasRelay = Boolean(baseUrl || apiKey);
    const modifiedModel =
      model !== state.defaults.claude.model || effort !== state.defaults.claude.effort;
    if (hasRelay) {
      summaryEl.textContent = `已配置中转站 · ${model} / ${effort}`;
      summaryEl.classList.add("is-configured");
    } else if (modifiedModel) {
      summaryEl.textContent = `自定义参数 · ${model} / ${effort}`;
      summaryEl.classList.add("is-configured");
    } else {
      summaryEl.textContent = `默认继承模板 · ${model} / ${effort}`;
      summaryEl.classList.remove("is-configured");
    }
  }

  let uploadedPrompt = null;
  function codexPromptText() {
    return uploadedPrompt === null ? byId("codex-pre-instructions").value : uploadedPrompt;
  }

  function updateStep4Summary() {
    const summaryEl = byId("step-4-summary");
    if (!summaryEl) return;
    const enabled = byId("codex-prompt-enabled").checked;
    const chars = Array.from(codexPromptText()).length;
    if (enabled && chars > 0) {
      summaryEl.textContent = `已启用 · ${chars} 字符`;
      summaryEl.classList.add("is-configured");
    } else if (enabled) {
      summaryEl.textContent = "已启用（待输入内容）";
      summaryEl.classList.add("is-configured");
    } else if (chars > 0) {
      summaryEl.textContent = `已填写 ${chars} 字符（未启用）`;
      summaryEl.classList.remove("is-configured");
    } else {
      summaryEl.textContent = "未启用";
      summaryEl.classList.remove("is-configured");
    }
  }

  function refreshModelPicker(engine) {
    const datalist = byId(`${engine}-model-presets`);
    const select = byId(`${engine}-model-select`);
    if (!datalist || !select) return;

    const presets = state.defaults[engine].presets || [];
    const fetched = state.fetchedModels[engine] || [];
    const seen = new Set();
    const merged = [];

    fetched.forEach((id) => {
      if (id && !seen.has(id)) {
        seen.add(id);
        merged.push({ id, source: "relay" });
      }
    });
    presets.forEach((id) => {
      if (id && !seen.has(id)) {
        seen.add(id);
        merged.push({ id, source: "official" });
      }
    });

    datalist.replaceChildren(
      ...merged.map((entry) => {
        const opt = document.createElement("option");
        opt.value = entry.id;
        return opt;
      })
    );

    select.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent =
      fetched.length > 0
        ? `已合并 ${fetched.length} 个中转站模型与官方预设，点击快选…`
        : "快速选用官方预设或已拉取模型…";
    select.append(placeholder);

    merged.forEach((entry) => {
      const opt = document.createElement("option");
      opt.value = entry.id;
      opt.textContent =
        entry.source === "relay" ? `${entry.id}（中转站）` : `${entry.id}（官方预设）`;
      select.append(opt);
    });

    renderCapabilities(engine);
  }

  function renderCapabilities(engine) {
    const input = byId(engine === "codex" ? "model" : "claude-model");
    const selected = input.value.trim() || state.defaults[engine].model;
    byId(`${engine}-model-select`).value = selected;
    const target = byId(`${engine}-capabilities`);
    const details = state.modelDetails[engine];
    target.classList.toggle("hidden", !details);
    target.textContent = !details ? "" : details.has(selected)
      ? `目录声明（未实测） · ${details.get(selected)}`
      : "当前模型未列入中转站目录，能力未知";
  }

  function clearProbe(engine) {
    state.probeGeneration[engine] += 1;
    setProbeStatus(engine, "");
    if (state.modelDetails[engine]) {
      state.modelDetails[engine] = null;
      state.fetchedModels[engine] = [];
      refreshModelPicker(engine);
    }
  }

  byId("codex-model-select").addEventListener("change", (event) => {
    if (event.target.value) {
      byId("model").value = event.target.value;
      renderCapabilities("codex");
      updateStep2Summary();
    }
  });

  byId("claude-model-select").addEventListener("change", (event) => {
    if (event.target.value) {
      byId("claude-model").value = event.target.value;
      renderCapabilities("claude");
      updateStep3Summary();
    }
  });

  async function loadConfigDefaults() {
    try {
      const data = await api("/api/config/defaults");
      if (data.codex) {
        state.defaults.codex = {
          model: data.codex.model || state.defaults.codex.model,
          reasoning_effort: data.codex.reasoning_effort || state.defaults.codex.reasoning_effort,
          plan_reasoning_effort:
            data.codex.plan_reasoning_effort || state.defaults.codex.plan_reasoning_effort,
          presets: Array.isArray(data.codex.presets) ? data.codex.presets : state.defaults.codex.presets,
        };
      }
      if (data.claude) {
        state.defaults.claude = {
          model: data.claude.model || state.defaults.claude.model,
          effort: data.claude.effort || state.defaults.claude.effort,
          presets: Array.isArray(data.claude.presets) ? data.claude.presets : state.defaults.claude.presets,
        };
      }
      refreshModelPicker("codex");
      refreshModelPicker("claude");
      updateStep2Summary();
      updateStep3Summary();
    } catch (_) {
      // keep SSR defaults if endpoint transiently fails
    }
  }

  /* Live credential pair validation */
  function validateCredentialPair(engine) {
    const isCodex = engine === "codex";
    const urlInput = byId(isCodex ? "base-url" : "claude-base-url");
    const keyInput = byId(isCodex ? "api-key" : "claude-api-key");
    const errEl = byId(isCodex ? "codex-pair-error" : "claude-pair-error");
    const label = isCodex ? "Codex" : "Claude";

    const urlVal = urlInput.value.trim();
    const keyVal = keyInput.value.trim();

    urlInput.classList.remove("is-invalid");
    keyInput.classList.remove("is-invalid");

    if (urlVal && !keyVal) {
      keyInput.classList.add("is-invalid");
      setInlineError(errEl, `已填写 ${label} 中转站地址，请同时填写 ${label} API Key（或两者同时留空稍后配置）`);
      return false;
    }
    if (!urlVal && keyVal) {
      urlInput.classList.add("is-invalid");
      setInlineError(errEl, `已填写 ${label} API Key，请同时填写 ${label} 中转站地址（或两者同时留空稍后配置）`);
      return false;
    }
    setInlineError(errEl, "");
    return true;
  }

  ["base-url", "api-key"].forEach((id) => {
    const el = byId(id);
    el.addEventListener("input", () => {
      clearProbe("codex");
      validateCredentialPair("codex");
      updateStep2Summary();
    });
    el.addEventListener("blur", () => validateCredentialPair("codex"));
  });

  ["claude-base-url", "claude-api-key"].forEach((id) => {
    const el = byId(id);
    el.addEventListener("input", () => {
      clearProbe("claude");
      validateCredentialPair("claude");
      updateStep3Summary();
    });
    el.addEventListener("blur", () => validateCredentialPair("claude"));
  });

  ["model", "effort", "custom-plan", "plan-effort"].forEach((id) => {
    byId(id).addEventListener("input", updateStep2Summary);
    byId(id).addEventListener("change", updateStep2Summary);
  });

  ["claude-model", "claude-effort"].forEach((id) => {
    byId(id).addEventListener("input", updateStep3Summary);
    byId(id).addEventListener("change", updateStep3Summary);
  });

  /* Provider connectivity test & model fetch */
  byId("model").addEventListener("input", () => renderCapabilities("codex"));
  byId("claude-model").addEventListener("input", () => renderCapabilities("claude"));

  function setProbeStatus(engine, text, kind = "") {
    const el = byId(`${engine}-probe-result`);
    if (!el) return;
    el.textContent = text;
    el.className = `probe-status${kind ? ` is-${kind}` : ""}${text ? "" : " hidden"}`;
  }

  async function probeProviderModels(engine) {
    const isCodex = engine === "codex";
    const urlInput = byId(isCodex ? "base-url" : "claude-base-url");
    const keyInput = byId(isCodex ? "api-key" : "claude-api-key");
    const btn = byId(`${engine}-test-models`);
    const baseUrl = urlInput.value.trim();
    const apiKey = keyInput.value.trim();
    clearProbe(engine);
    const generation = state.probeGeneration[engine];

    if (!baseUrl || !apiKey) {
      if (!baseUrl) urlInput.classList.add("is-invalid");
      if (!apiKey) keyInput.classList.add("is-invalid");
      setInlineError(
        byId(`${engine}-pair-error`),
        "请先成对填写中转站地址（HTTPS Base URL）与 API Key，再测试连接"
      );
      setProbeStatus(engine, "", "");
      (!baseUrl ? urlInput : keyInput).focus();
      return;
    }
    setInlineError(byId(`${engine}-pair-error`), "");
    urlInput.classList.remove("is-invalid");
    keyInput.classList.remove("is-invalid");

    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "测试连接中…";
    setProbeStatus(engine, "正在安全探测中转站模型列表…", "");

    try {
      const data = await api("/api/provider/models", {
        method: "POST",
        body: JSON.stringify({ engine, base_url: baseUrl, api_key: apiKey }),
      });
      if (generation !== state.probeGeneration[engine]) return;
      if (!data.ok) {
        const latencyText = Number.isFinite(data.latency_ms) ? `（${data.latency_ms} ms）` : "";
        setProbeStatus(engine, `${data.error || "连接测试失败"}${latencyText}`, "error");
        return;
      }
      const models = Array.isArray(data.models) ? data.models : [];
      state.fetchedModels[engine] = models;
      state.modelDetails[engine] = new Map(
        data.items.map(item => [item.id, item.capability_summary || "能力未知"])
      );
      refreshModelPicker(engine);
      setProbeStatus(
        engine,
        `✓ 连接正常 · ${data.latency_ms} ms · 已拉取 ${data.count} 个模型`,
        "ok"
      );
    } catch (exc) {
      if (generation !== state.probeGeneration[engine]) return;
      setProbeStatus(engine, exc.message || "中转站探测失败", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }

  byId("codex-test-models").addEventListener("click", () => probeProviderModels("codex"));
  byId("claude-test-models").addEventListener("click", () => probeProviderModels("claude"));

  /* Step 1: Telegram Bot binding & auto-restore */
  function updateGenerateGate() {
    const canGenerate = state.bound && !state.deploymentActive;
    byId("generate").disabled = !canGenerate;
    const hint = byId("generate-hint");
    if (hint) {
      if (state.deploymentActive) {
        hint.textContent = "已生成当前部署任务，如需再次部署请点击下方「开始新部署」";
        hint.classList.remove("hidden");
      } else if (!state.bound) {
        hint.textContent = "请先完成步骤 1 的 Telegram Bot 绑定";
        hint.classList.remove("hidden");
      } else {
        hint.classList.add("hidden");
      }
    }
  }

  function setStep1Badge(text, cls) {
    const badge = byId("step1-badge");
    if (!badge) return;
    badge.textContent = text;
    badge.className = `pill ${cls}`;
  }

  function buildFallbackStartUrl(bot, startCommand) {
    if (!bot || !bot.username) return "";
    const raw = String(startCommand || "").trim();
    const parts = raw.split(/\s+/);
    const challenge = parts.length >= 2 ? parts[1] : "";
    if (!challenge || challenge === "请重新验证") return "";
    return `https://t.me/${encodeURIComponent(bot.username)}?start=${encodeURIComponent(challenge)}`;
  }

  function renderBotWaiting(data) {
    const box = byId("bot-status");
    box.className = "status-box is-waiting";
    box.replaceChildren();

    const title = document.createElement("p");
    title.className = "status-box-title";
    title.textContent = `已识别 Bot @${data.bot.username}（ID: ${data.bot.id}）`;

    const sub = document.createElement("p");
    sub.className = "status-box-sub";
    sub.textContent = "请点击下方深链打开 Telegram 并点击 Start，或复制下方口令私聊发送给该 Bot：";

    const cmdRow = document.createElement("div");
    cmdRow.className = "start-cmd-box mono";
    const cmdCode = document.createElement("code");
    cmdCode.textContent = data.start_command || "";
    cmdRow.append(cmdCode);

    const actions = document.createElement("div");
    actions.className = "bot-bind-actions";

    const startUrl = data.start_url || buildFallbackStartUrl(data.bot, data.start_command);
    if (startUrl && startUrl.startsWith("https://t.me/")) {
      const link = document.createElement("a");
      link.id = "bot-start-link";
      link.className = "button-link button-primary";
      link.href = startUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "一键打开 Telegram 绑定 ↗";
      actions.append(link);
    }

    const copyBtn = document.createElement("button");
    copyBtn.id = "copy-start-cmd";
    copyBtn.type = "button";
    copyBtn.className = "button-secondary";
    copyBtn.textContent = "复制 /start 口令";
    copyBtn.addEventListener("click", async () => {
      const cmdText = data.start_command || "";
      try {
        await navigator.clipboard.writeText(cmdText);
        copyBtn.textContent = "已复制";
      } catch (_) {
        copyBtn.textContent = "请手动复制";
      }
      setTimeout(() => {
        copyBtn.textContent = "复制 /start 口令";
      }, 1500);
    });
    actions.append(copyBtn);

    box.append(title, sub, cmdRow, actions);
    setStep1Badge("等待 /start", "pill-warning");
  }

  function renderBotBound(data) {
    const box = byId("bot-status");
    box.className = "status-box is-success";
    box.replaceChildren();

    const title = document.createElement("p");
    title.className = "status-box-title";
    title.textContent = `✓ Telegram Bot 已绑定 · @${data.bot.username}`;

    const meta = document.createElement("div");
    meta.className = "bot-bound-meta mono";

    const userChip = document.createElement("span");
    userChip.className = "bot-bound-chip";
    userChip.textContent = `User ID 已识别 ${data.user_id}`;

    const chatChip = document.createElement("span");
    chatChip.className = "bot-bound-chip";
    chatChip.textContent = `Chat ID 已识别 ${data.chat_id}`;

    meta.append(userChip, chatChip);
    box.append(title, meta);
    setStep1Badge("已绑定", "pill-success");
  }

  function renderBotMessage(text, mode = "waiting") {
    const box = byId("bot-status");
    const cls = mode === "failed" ? "is-error" : mode === "ok" ? "is-success" : "is-waiting";
    box.className = `status-box ${cls}`;
    box.replaceChildren();
    const p = document.createElement("p");
    p.className = "status-box-title";
    p.textContent = text;
    box.append(p);
    if (mode === "failed") {
      setStep1Badge("验证失败", "pill-danger");
    }
  }

  function stopBindingPoll() {
    if (state.bindingTimer !== null) {
      clearInterval(state.bindingTimer);
      state.bindingTimer = null;
    }
  }

  async function pollBinding() {
    try {
      const data = await api("/api/telegram/bind");
      if (data.bound) {
        state.bound = true;
        stopBindingPoll();
        renderBotBound(data);
        updateGenerateGate();
      } else if (data.verified) {
        state.bound = false;
        renderBotWaiting(data);
        updateGenerateGate();
      } else {
        state.bound = false;
        stopBindingPoll();
        updateGenerateGate();
      }
      return data;
    } catch (exc) {
      stopBindingPoll();
      renderBotMessage(exc.message || "绑定状态查询失败", "failed");
      return null;
    }
  }

  async function restoreTelegramBinding() {
    try {
      const data = await api("/api/telegram/bind");
      if (data.bound) {
        state.bound = true;
        stopBindingPoll();
        renderBotBound(data);
        updateGenerateGate();
      } else if (data.verified) {
        state.bound = false;
        renderBotWaiting(data);
        updateGenerateGate();
        stopBindingPoll();
        state.bindingTimer = setInterval(pollBinding, 2200);
      } else {
        state.bound = false;
        byId("bot-status").className = "status-box hidden";
        setStep1Badge("待绑定", "pill-neutral");
        updateGenerateGate();
      }
    } catch (_) {
      // leave clean initial state on transient failure
    }
  }

  byId("verify-bot").addEventListener("click", async () => {
    const token = byId("bot-token").value.trim();
    if (!token) {
      renderBotMessage("请输入有效的 Telegram Bot Token", "failed");
      byId("bot-token").focus();
      return;
    }
    const button = byId("verify-bot");
    button.disabled = true;
    state.bound = false;
    updateGenerateGate();
    renderBotMessage("正在向 Telegram 验证 Bot 身份…", "waiting");
    try {
      const data = await api("/api/telegram/verify", {
        method: "POST",
        body: JSON.stringify({ bot_token: token }),
      });
      state.verifiedToken = token;
      renderBotWaiting(data);
      stopBindingPoll();
      state.bindingTimer = setInterval(pollBinding, 2200);
      await pollBinding();
    } catch (exc) {
      renderBotMessage(exc.message || "Bot 验证失败", "failed");
    } finally {
      button.disabled = false;
    }
  });

  byId("bot-token").addEventListener("input", (event) => {
    const val = event.target.value.trim();
    if (!val && !state.verifiedToken) return;
    if (val !== state.verifiedToken) {
      state.bound = false;
      stopBindingPoll();
      updateGenerateGate();
      if (state.verifiedToken || val) {
        renderBotMessage("Bot Token 已变更，请点击「验证 Bot」重新验证。", "waiting");
        setStep1Badge("待重新验证", "pill-warning");
      }
    }
  });

  /* Step 4: Pre-instructions & custom upload dropzone */
  function updateCodexPromptCount() {
    const text = codexPromptText();
    const bytes = new TextEncoder().encode(text).length;
    byId("codex-prompt-count").textContent = `${Array.from(text).length} 字符 · ${bytes} / ${MAX_PROMPT_BYTES} 字节`;
    byId("codex-pre-instructions").setCustomValidity(bytes > MAX_PROMPT_BYTES ? "内容不能超过 128 KiB" : "");
    if (bytes > MAX_PROMPT_BYTES) {
      setInlineError(byId("codex-prompt-error"), "前置指令内容超过 128 KiB 上限，请精简后再提交");
    }
    updateStep4Summary();
  }

  byId("codex-prompt-enabled").addEventListener("change", updateStep4Summary);
  byId("codex-pre-instructions").addEventListener("input", () => {
    uploadedPrompt = null;
    setInlineError(byId("codex-prompt-error"), "");
    updateCodexPromptCount();
  });

  async function handlePromptFile(file) {
    const errEl = byId("codex-prompt-error");
    const loadedEl = byId("codex-prompt-file-status");
    setInlineError(errEl, "");
    loadedEl.classList.add("hidden");
    loadedEl.textContent = "";

    if (!file) return;
    const lowerName = file.name.toLowerCase();
    if ((!lowerName.endsWith(".txt") && !lowerName.endsWith(".md")) || file.size > MAX_PROMPT_BYTES) {
      setInlineError(errEl, "仅支持不超过 128 KiB 的 UTF-8 .txt 或 .md 文件");
      return;
    }
    try {
      const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
      const value = decoder.decode(await file.arrayBuffer());
      if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value)) {
        throw new Error("文件包含非文本控制字符，请检查后重试");
      }
      if (value === "" || value === "\ufeff") {
        throw new Error("文件内容为空，原内容未修改");
      }
      uploadedPrompt = value;
      byId("codex-pre-instructions").value = value;
      byId("codex-prompt-enabled").checked = true;
      updateCodexPromptCount();
      loadedEl.textContent = `✓ 已载入文件：${file.name}（${file.size} 字节）`;
      loadedEl.classList.remove("hidden");
    } catch (exc) {
      setInlineError(errEl, `文件读取失败：${exc.message}`);
    }
  }

  byId("codex-prompt-file").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    await handlePromptFile(file);
    event.target.value = "";
  });

  const dropzone = byId("codex-prompt-dropzone");
  if (dropzone) {
    ["dragenter", "dragover"].forEach((evtName) => {
      dropzone.addEventListener(evtName, (event) => {
        event.preventDefault();
        dropzone.classList.add("is-dragover");
      });
    });
    ["dragleave", "dragend"].forEach((evtName) => {
      dropzone.addEventListener(evtName, () => {
        dropzone.classList.remove("is-dragover");
      });
    });
    dropzone.addEventListener("drop", async (event) => {
      event.preventDefault();
      dropzone.classList.remove("is-dragover");
      const file = event.dataTransfer && event.dataTransfer.files ? event.dataTransfer.files[0] : null;
      await handlePromptFile(file);
    });
  }

  updateCodexPromptCount();

  /* Plan mode effort toggle */
  byId("custom-plan").addEventListener("change", (event) => {
    byId("plan-row").classList.toggle("hidden", !event.target.checked);
    updateStep2Summary();
  });

  byId("effort").addEventListener("change", () => {
    if (!byId("custom-plan").checked) {
      byId("plan-effort").value = byId("effort").value;
    }
    updateStep2Summary();
  });

  /* Form submit: generate one-time encrypted deployment command */
  byId("deploy-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const formError = byId("form-error");
    setInlineError(formError, "");

    if (!state.bound) {
      setInlineError(formError, "请先完成步骤 1 的 Telegram Bot 绑定");
      return;
    }
    if (!validateCredentialPair("codex")) {
      setAccordionExpanded(2, true);
      setInlineError(formError, "请补全步骤 2 中成对的 Codex 中转站地址与 API Key");
      return;
    }
    if (!validateCredentialPair("claude")) {
      setAccordionExpanded(3, true);
      setInlineError(formError, "请补全步骤 3 中成对的 Claude 中转站地址与 API Key");
      return;
    }
    if (new TextEncoder().encode(codexPromptText()).length > MAX_PROMPT_BYTES) {
      setAccordionExpanded(4, true);
      setInlineError(byId("codex-prompt-error"), "前置指令不能超过 128 KiB");
      return;
    }

    const button = byId("generate");
    const originalLabel = button.textContent;
    button.disabled = true;
    button.textContent = "正在加密生成…";

    try {
      const data = await api("/api/deployments", {
        method: "POST",
        body: JSON.stringify({
          base_url: byId("base-url").value,
          api_key: byId("api-key").value,
          model: byId("model").value,
          reasoning_effort: byId("effort").value,
          plan_reasoning_effort: byId("custom-plan").checked ? byId("plan-effort").value : null,
          codex_pre_instructions_enabled: byId("codex-prompt-enabled").checked,
          codex_pre_instructions: codexPromptText(),
          claude_base_url: byId("claude-base-url").value,
          claude_api_key: byId("claude-api-key").value,
          claude_model: byId("claude-model").value,
          claude_effort: byId("claude-effort").value,
        }),
      });

      // Immediately clear sensitive inputs from DOM
      byId("api-key").value = "";
      byId("claude-api-key").value = "";
      byId("codex-pre-instructions").value = "";
      uploadedPrompt = null;
      byId("codex-prompt-file").value = "";
      byId("codex-prompt-file-status").classList.add("hidden");
      updateCodexPromptCount();
      byId("bot-token").value = "";
      state.verifiedToken = "";

      state.deploymentId = data.id;
      state.deploymentActive = true;
      updateGenerateGate();

      byId("deployment-id").textContent = `#${data.id}`;
      byId("command").textContent = data.command;
      byId("deployment-expiry").textContent = `有效期至 ${formatTimestamp(data.expires_at)}`;
      const progressBar = byId("deploy-progress");
      progressBar.value = 5;
      progressBar.className = "deploy-progress";
      byId("deployment-state").textContent = "待领取";
      byId("deployment-state").className = "pill pill-warning";
      setInlineError(byId("deployment-error"), "");

      byId("deployment").classList.remove("hidden");
      byId("deployment").scrollIntoView({ behavior: "smooth", block: "start" });

      clearInterval(state.deploymentTimer);
      state.deploymentTimer = setInterval(pollDeployment, 2000);
      await pollDeployment();
      await refreshRecentDeployments();
    } catch (exc) {
      setInlineError(formError, exc.message || "生成部署命令失败");
      button.disabled = false;
    } finally {
      button.textContent = originalLabel;
    }
  });

  async function pollDeployment() {
    if (!state.deploymentId) return;
    try {
      const data = await api(`/api/deployments/${state.deploymentId}`);
      const list = byId("progress-list");
      const progressItems = Array.isArray(data.progress) ? data.progress : [];
      list.replaceChildren(
        ...progressItems.map((item) => {
          const li = document.createElement("li");
          const label = item.label || STAGE_NAMES[item.stage] || item.stage;
          li.textContent = `${label}${item.detail ? ` · ${item.detail}` : ""}`;
          return li;
        })
      );

      const statusUpper = String(data.status || "WAITING").toUpperCase();
      const stateBadge = byId("deployment-state");
      stateBadge.textContent = translateDeployStatus(statusUpper);
      stateBadge.className = statusPillClass(statusUpper);

      const progressBar = byId("deploy-progress");
      if (statusUpper === "SUCCESS") {
        progressBar.value = 100;
        progressBar.className = "deploy-progress is-success";
      } else if (statusUpper === "FAILED" || statusUpper === "EXPIRED") {
        progressBar.value = Math.max(15, Math.min(95, Math.round((progressItems.length / TOTAL_INSTALL_STAGES) * 100)));
        progressBar.className = "deploy-progress is-failed";
      } else {
        const pct = progressItems.length === 0
          ? 5
          : Math.min(95, Math.max(12, Math.round((progressItems.length / TOTAL_INSTALL_STAGES) * 100)));
        progressBar.value = pct;
        progressBar.className = "deploy-progress";
      }

      setInlineError(byId("deployment-error"), data.error || "");

      if (["SUCCESS", "FAILED", "EXPIRED"].includes(statusUpper)) {
        clearInterval(state.deploymentTimer);
        state.deploymentTimer = null;
        await refreshRecentDeployments();
      }
    } catch (exc) {
      setInlineError(byId("deployment-error"), exc.message || "部署进度查询失败");
    }
  }

  byId("new-deployment-btn").addEventListener("click", async () => {
    clearInterval(state.deploymentTimer);
    state.deploymentTimer = null;
    state.deploymentId = null;
    state.deploymentActive = false;

    byId("deployment").classList.add("hidden");
    byId("progress-list").replaceChildren();
    byId("command").textContent = "";
    setInlineError(byId("deployment-error"), "");
    setInlineError(byId("form-error"), "");

    // Reset optional fields back to authoritative defaults
    byId("base-url").value = "";
    byId("api-key").value = "";
    byId("claude-base-url").value = "";
    byId("claude-api-key").value = "";
    byId("model").value = state.defaults.codex.model;
    byId("effort").value = state.defaults.codex.reasoning_effort;
    byId("plan-effort").value = state.defaults.codex.plan_reasoning_effort;
    const customPlan =
      state.defaults.codex.plan_reasoning_effort !== state.defaults.codex.reasoning_effort;
    byId("custom-plan").checked = customPlan;
    byId("plan-row").classList.toggle("hidden", !customPlan);
    byId("claude-model").value = state.defaults.claude.model;
    byId("claude-effort").value = state.defaults.claude.effort;
    byId("codex-prompt-enabled").checked = false;
    byId("codex-pre-instructions").value = "";
    uploadedPrompt = null;
    byId("codex-prompt-file").value = "";
    byId("codex-prompt-file-status").classList.add("hidden");
    setInlineError(byId("codex-prompt-error"), "");
    setInlineError(byId("codex-pair-error"), "");
    setInlineError(byId("claude-pair-error"), "");
    clearProbe("codex");
    clearProbe("claude");
    renderCapabilities("codex");
    renderCapabilities("claude");
    [2, 3, 4].forEach((n) => setAccordionExpanded(n, false));
    updateCodexPromptCount();
    updateStep2Summary();
    updateStep3Summary();

    await restoreTelegramBinding();
    byId("deploy-form").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  async function copyWithButtonFeedback(text, btn, defaultLabel) {
    if (!btn) return;
    const value = String(text || "").trim();
    let copied = false;
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(value);
        copied = true;
      } catch (_) {
        copied = false;
      }
    }
    if (!copied) {
      try {
        const ta = document.createElement("textarea");
        ta.value = value;
        ta.setAttribute("readonly", "");
        ta.className = "sr-only";
        document.body.append(ta);
        ta.select();
        copied = Boolean(document.execCommand && document.execCommand("copy"));
        ta.remove();
      } catch (_) {
        copied = false;
      }
    }
    btn.textContent = copied ? "已复制" : "请手动复制";
    if (btn._copyResetTimer) {
      clearTimeout(btn._copyResetTimer);
    }
    btn._copyResetTimer = setTimeout(() => {
      btn.textContent = defaultLabel;
      btn._copyResetTimer = null;
    }, 1500);
  }

  byId("copy-command").addEventListener("click", async () => {
    await copyWithButtonFeedback(byId("command").textContent, byId("copy-command"), "复制命令");
  });

  /* Sidebar: Collapsible v2.x migration card */
  const legacyMigrateTrigger = byId("toggle-legacy-migrate");
  const legacyMigratePanel = byId("panel-legacy-migrate");
  if (legacyMigrateTrigger && legacyMigratePanel) {
    legacyMigrateTrigger.addEventListener("click", () => {
      const currentlyOpen = legacyMigrateTrigger.getAttribute("aria-expanded") === "true";
      legacyMigrateTrigger.setAttribute("aria-expanded", currentlyOpen ? "false" : "true");
      legacyMigratePanel.classList.toggle("hidden", currentlyOpen);
    });
  }

  const copyMigrateBtn = byId("copy-migrate-command");
  if (copyMigrateBtn) {
    copyMigrateBtn.addEventListener("click", async () => {
      const cmdEl = byId("migrate-command");
      await copyWithButtonFeedback(cmdEl ? cmdEl.textContent : "", copyMigrateBtn, "复制迁移命令");
    });
  }

  /* Sidebar: Components auto-tracking card */
  function setComponentFeedback(text, kind = "ok") {
    const el = byId("component-feedback");
    if (!el) return;
    const msg = String(text || "").trim();
    el.textContent = msg;
    el.className = `feedback-line${kind === "error" ? " is-error" : kind === "muted" ? " is-muted" : ""}${msg ? "" : " hidden"}`;
  }

  function syncComponentRollbackState() {
    const select = byId("component-history-select");
    const btn = byId("component-rollback-btn");
    const hint = byId("component-rollback-hint");
    if (!select || !btn || !hint) return;

    const history = state.componentHistory;
    const selectedId = select.value;
    const selectedRel = history.find((rel) => rel.id === selectedId);

    if (state.componentBusy) {
      btn.disabled = true;
      hint.classList.add("hidden");
      return;
    }
    if (history.length <= 1 || !selectedRel) {
      btn.disabled = true;
      hint.textContent = "暂无可回退的历史快照";
      hint.classList.remove("hidden");
      return;
    }
    if (selectedRel.is_active) {
      btn.disabled = true;
      hint.textContent = "当前已运行该版本，请选择其他历史快照回退";
      hint.classList.remove("hidden");
      return;
    }
    btn.disabled = false;
    hint.textContent = "";
    hint.classList.add("hidden");
  }

  function renderComponentsStatus(status, selectActive = false) {
    if (!status || !status.current) return;
    const cur = status.current;
    const base = status.baseline || {};
    const job = status.latest_job;
    const alert = status.alert;
    const history = Array.isArray(status.history) ? status.history : [];
    state.componentHistory = history;

    const codexText = cur.codex_version
      ? (cur.codex_cli_version && cur.codex_cli_version !== cur.codex_version
        ? `${cur.codex_version} / ${cur.codex_cli_version}`
        : cur.codex_version)
      : "未发布";
    byId("component-codex-version").textContent = codexText;
    byId("component-claude-version").textContent = cur.claude_version || "未发布";

    const topCodex = byId("topbar-codex-ver");
    const topClaude = byId("topbar-claude-ver");
    if (topCodex) topCodex.textContent = cur.codex_version || base.codex_version || "-";
    if (topClaude) topClaude.textContent = cur.claude_version || base.claude_version || "-";

    const relIdEl = byId("component-release-id");
    relIdEl.textContent = cur.release_id || "未发布";
    relIdEl.title = cur.release_id || "";

    byId("component-sha-hint").textContent = cur.manifest_sha256
      ? `SHA-256 ${cur.manifest_sha256.slice(0, 12)}…`
      : "等待首次签发";

    const sigBadge = byId("component-sig-badge");
    if (cur.manifest_present && cur.signature_valid) {
      sigBadge.className = "pill pill-success";
      sigBadge.textContent = "Ed25519 已验签";
    } else if (cur.manifest_present) {
      sigBadge.className = "pill pill-danger";
      sigBadge.textContent = "签名异常";
    } else {
      sigBadge.className = "pill pill-warning";
      sigBadge.textContent = "未初始化";
    }

    const lastSyncEl = byId("component-last-sync");
    if (job && (job.completed_at || job.created_at)) {
      lastSyncEl.textContent = formatTimestamp(job.completed_at || job.created_at);
    } else if (cur.published_at) {
      lastSyncEl.textContent = formatIsoOrTimestamp(cur.published_at);
    } else {
      lastSyncEl.textContent = "尚未巡检";
    }

    const jobStatusEl = byId("component-job-status");
    const rawJobStatus = job ? job.status : "IDLE";
    jobStatusEl.textContent = translateJobStatus(rawJobStatus);
    jobStatusEl.className = statusPillClass(rawJobStatus);

    const alertBox = byId("component-alert");
    if (alert) {
      alertBox.classList.remove("hidden");
      const alertUpper = String(alert.status || "").toUpperCase();
      byId("component-alert-title").textContent =
        alertUpper === "BLOCKED"
          ? "自检已拦截 · 当前线上稳定基线未受影响"
          : "组件检查失败 · 当前线上稳定基线未受影响";
      byId("component-alert-summary").textContent = alert.summary || "组件巡检未通过";

      const candEl = byId("component-alert-candidates");
      if (alert.candidate_codex_version || alert.candidate_claude_version) {
        candEl.textContent = `候选版本：Codex ${alert.candidate_codex_version || "-"} / Claude ${alert.candidate_claude_version || "-"}`;
        candEl.classList.remove("hidden");
      } else {
        candEl.textContent = "";
        candEl.classList.add("hidden");
      }

      const checksEl = byId("component-alert-checks");
      const failedChecks = Array.isArray(alert.checks)
        ? alert.checks.filter((chk) => chk && chk.passed === false)
        : [];
      checksEl.replaceChildren();
      if (failedChecks.length > 0) {
        failedChecks.forEach((chk) => {
          const li = document.createElement("li");
          const nameEl = document.createElement("strong");
          nameEl.className = "mono";
          nameEl.textContent = chk.name || "check";
          li.append(nameEl, document.createTextNode(`：${chk.detail || ""}`));
          checksEl.append(li);
        });
        checksEl.classList.remove("hidden");
      } else {
        checksEl.classList.add("hidden");
      }
    } else {
      alertBox.classList.add("hidden");
    }

    const select = byId("component-history-select");
    const prevValue = select.value;
    select.replaceChildren();
    if (history.length === 0) {
      const emptyOpt = document.createElement("option");
      emptyOpt.value = "";
      emptyOpt.textContent = "暂无历史稳定快照";
      select.append(emptyOpt);
    } else {
      history.forEach((rel) => {
        const opt = document.createElement("option");
        opt.value = rel.id;
        opt.textContent = `Codex ${rel.codex_version} / Claude ${rel.claude_version} · ${rel.id}${rel.is_active ? "（当前）" : ""}`;
        select.append(opt);
      });
      if (!selectActive && prevValue && history.some((rel) => rel.id === prevValue)) {
        select.value = prevValue;
      } else {
        const activeRel = history.find((rel) => rel.is_active);
        select.value = activeRel ? activeRel.id : history[0].id;
      }
    }
    byId("component-check-btn").disabled = state.componentBusy;
    syncComponentRollbackState();
  }

  async function refreshComponentsStatus(selectActive = false) {
    const status = await api("/api/components/status");
    renderComponentsStatus(status, selectActive);
    return status;
  }

  function setComponentBusy(busy) {
    state.componentBusy = busy;
    byId("component-check-btn").disabled = busy;
    syncComponentRollbackState();
  }

  function stopComponentJobPolling() {
    if (state.componentJobTimer !== null) {
      clearTimeout(state.componentJobTimer);
      state.componentJobTimer = null;
    }
  }

  async function pollComponentJob(jobId, actionLabel, attempts = 0) {
    stopComponentJobPolling();
    try {
      const job = await api(`/api/components/jobs/${encodeURIComponent(jobId)}`);
      const jobStatusEl = byId("component-job-status");
      jobStatusEl.textContent = translateJobStatus(job.status);
      jobStatusEl.className = statusPillClass(job.status);

      if (["PENDING", "RUNNING"].includes(job.status)) {
        if (attempts >= 180) {
          setComponentBusy(false);
          setComponentFeedback(`${actionLabel}仍在后台运行，请稍后刷新查看。`, "muted");
          return;
        }
        const delayMs = attempts < 2 ? 350 : 900;
        state.componentJobTimer = setTimeout(() => {
          pollComponentJob(jobId, actionLabel, attempts + 1);
        }, delayMs);
        return;
      }

      setComponentBusy(false);
      await refreshComponentsStatus(true);
      if (job.status === "SUCCEEDED") {
        setComponentFeedback(job.log_summary || `${actionLabel}完成。`, "ok");
      } else if (job.status === "NO_UPDATE") {
        setComponentFeedback(job.log_summary || "当前已是最新稳定版本，无需更新。", "ok");
      } else {
        setComponentFeedback(job.error_summary || `${actionLabel}未通过，线上基线保持不变。`, "error");
      }
    } catch (exc) {
      setComponentBusy(false);
      setComponentFeedback(exc.message || `${actionLabel}状态查询失败`, "error");
    }
  }

  byId("component-history-select").addEventListener("change", () => {
    byId("component-rollback-confirm").classList.add("hidden");
    state.pendingRollbackId = "";
    syncComponentRollbackState();
  });

  byId("component-check-btn").addEventListener("click", async () => {
    byId("component-rollback-confirm").classList.add("hidden");
    state.pendingRollbackId = "";
    setComponentBusy(true);
    setComponentFeedback("已提交上游巡检任务，正在等待隔离沙箱自检…", "muted");
    try {
      const data = await api("/api/components/check", { method: "POST", body: "{}" });
      await pollComponentJob(data.job.id, "组件检查");
    } catch (exc) {
      setComponentBusy(false);
      setComponentFeedback(exc.message || "发起组件检查失败", "error");
    }
  });

  byId("component-rollback-btn").addEventListener("click", () => {
    const releaseId = byId("component-history-select").value;
    const target = state.componentHistory.find((item) => item.id === releaseId);
    if (!releaseId || !target || target.is_active) {
      syncComponentRollbackState();
      return;
    }
    state.pendingRollbackId = releaseId;
    const summary = `${releaseId}（Codex ${target.codex_version} / Claude ${target.claude_version}）`;
    byId("component-rollback-confirm-text").textContent =
      `确认将线上组件基线原子回退至 ${summary}？后台将先校验 Ed25519 签名与 SHA-256 哈希。`;
    byId("component-rollback-confirm").classList.remove("hidden");
  });

  byId("component-rollback-cancel-btn").addEventListener("click", () => {
    state.pendingRollbackId = "";
    byId("component-rollback-confirm").classList.add("hidden");
  });

  byId("component-rollback-confirm-btn").addEventListener("click", async () => {
    const releaseId = state.pendingRollbackId || byId("component-history-select").value;
    byId("component-rollback-confirm").classList.add("hidden");
    state.pendingRollbackId = "";
    if (!releaseId) return;
    setComponentBusy(true);
    setComponentFeedback(`已提交回退任务（${releaseId}），正在验签并原子切换…`, "muted");
    try {
      const data = await api("/api/components/rollback", {
        method: "POST",
        body: JSON.stringify({ release_id: releaseId }),
      });
      await pollComponentJob(data.job.id, "组件回退");
    } catch (exc) {
      setComponentBusy(false);
      setComponentFeedback(exc.message || "发起组件回退失败", "error");
    }
  });

  /* Sidebar: Recent deployments card feed */
  function renderRecentDeployments(items) {
    const list = byId("recent-deployments-list");
    if (!list) return;
    list.replaceChildren();
    if (!Array.isArray(items) || items.length === 0) {
      const emptyLi = document.createElement("li");
      emptyLi.className = "feed-empty";
      emptyLi.textContent = "暂无部署记录";
      list.append(emptyLi);
      return;
    }
    items.forEach((item) => {
      const li = document.createElement("li");
      li.className = "deploy-feed-item";

      const head = document.createElement("div");
      head.className = "feed-item-head";

      const ids = document.createElement("div");
      ids.className = "feed-item-ids";

      const idSpan = document.createElement("span");
      idSpan.className = "mono feed-id";
      idSpan.textContent = `#${item.id}`;
      ids.append(idSpan);

      const verSpan = document.createElement("span");
      verSpan.className = "mono feed-ver";
      verSpan.textContent = `v${item.gateway_version}`;
      ids.append(verSpan);

      if (item.legacy) {
        const legacyTag = document.createElement("span");
        legacyTag.className = "pill pill-legacy";
        legacyTag.textContent = "v2 历史";
        ids.append(legacyTag);
      }

      const pill = document.createElement("span");
      pill.className = statusPillClass(item.status);
      pill.textContent = translateDeployStatus(item.status);

      head.append(ids, pill);

      const meta = document.createElement("div");
      meta.className = "feed-item-meta";

      const summary = document.createElement("span");
      summary.className = "feed-summary";
      const summaryText = item.error_summary || item.last_stage_label || "等待目标主机领取";
      summary.textContent = summaryText;
      summary.title = summaryText;

      const timeEl = document.createElement("time");
      timeEl.className = "mono feed-time";
      timeEl.textContent = formatTimestamp(item.created_at);

      meta.append(summary, timeEl);
      li.append(head, meta);
      list.append(li);
    });
  }

  async function refreshRecentDeployments() {
    try {
      const data = await api("/api/deployments");
      renderRecentDeployments(data.deployments || []);
    } catch (_) {
      // keep existing items on transient failure
    }
  }

  byId("logout").addEventListener("click", async () => {
    await api("/api/logout", { method: "POST" });
    location.reload();
  });

  document.querySelectorAll("[data-time]").forEach((node) => {
    node.textContent = formatTimestamp(node.dataset.time);
  });

  updateStep2Summary();
  updateStep3Summary();
  updateStep4Summary();
  restoreTelegramBinding();
  loadConfigDefaults();
  refreshComponentsStatus().catch(() => {});
})();
