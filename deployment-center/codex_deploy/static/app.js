(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const byId = (id) => document.getElementById(id);

  const state = {
    bound: false,
    verifiedToken: "",
    bindingTimer: null,
    deploymentTimer: null,
    deploymentId: null,
    componentJobTimer: null,
    componentBusy: false,
    componentHistory: [],
    pendingRollbackId: "",
  };

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.method && options.method !== "GET") headers["X-CSRF-Token"] = csrf;
    if (options.body) headers["Content-Type"] = "application/json";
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
    return new Date(num * 1000).toLocaleString();
  }

  function formatIsoOrTimestamp(value) {
    if (value === null || value === undefined || value === "") return "尚未巡检";
    if (typeof value === "number") return formatTimestamp(value);
    const parsed = Date.parse(String(value));
    if (!Number.isNaN(parsed)) return new Date(parsed).toLocaleString();
    return String(value);
  }

  function statusPillClass(status) {
    const upper = String(status || "").toUpperCase();
    if (["SUCCESS", "SUCCEEDED", "NO_UPDATE"].includes(upper)) return "pill pill-success";
    if (["FAILED", "EXPIRED", "BLOCKED", "SIGNATURE_INVALID"].includes(upper)) return "pill pill-danger";
    if (["WAITING", "CLAIMED", "PENDING", "RUNNING"].includes(upper)) return "pill pill-warning";
    return "pill pill-slate";
  }

  function setComponentFeedback(text, kind = "ok") {
    const el = byId("component-feedback");
    if (!el) return;
    el.textContent = text;
    el.className = `feedback-line${kind === "error" ? " is-error" : kind === "muted" ? " is-muted" : ""}`;
  }

  function renderComponentsStatus(status) {
    if (!status || !status.current) return;
    const cur = status.current;
    const job = status.latest_job;
    const alert = status.alert;
    const history = Array.isArray(status.history) ? status.history : [];
    state.componentHistory = history;

    const codexText = cur.codex_version
      ? (cur.codex_cli_version && cur.codex_cli_version !== cur.codex_version
        ? `${cur.codex_version} / CLI ${cur.codex_cli_version}`
        : cur.codex_version)
      : "未发布";
    byId("component-codex-version").textContent = codexText;
    byId("component-claude-version").textContent = cur.claude_version || "未发布";
    byId("component-release-id").textContent = cur.release_id || "未发布";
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
    const jobStateText = job ? job.status : "IDLE";
    jobStatusEl.textContent = jobStateText;
    jobStatusEl.className = statusPillClass(jobStateText);

    const alertBox = byId("component-alert");
    if (alert) {
      alertBox.classList.remove("hidden");
      byId("component-alert-title").textContent = `组件自动追新告警（${alert.status}）`;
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
      byId("component-rollback-btn").disabled = true;
    } else {
      history.forEach((rel) => {
        const opt = document.createElement("option");
        opt.value = rel.id;
        opt.textContent = `Codex ${rel.codex_version} / Claude ${rel.claude_version} · ${rel.id}${rel.is_active ? "（当前）" : ""}`;
        select.append(opt);
      });
      if (prevValue && history.some((rel) => rel.id === prevValue)) {
        select.value = prevValue;
      } else {
        const firstArchived = history.find((rel) => !rel.is_active);
        select.value = firstArchived ? firstArchived.id : history[0].id;
      }
      byId("component-rollback-btn").disabled = state.componentBusy;
    }
    byId("component-check-btn").disabled = state.componentBusy;
  }

  async function refreshComponentsStatus() {
    const status = await api("/api/components/status");
    renderComponentsStatus(status);
    return status;
  }

  function setComponentBusy(busy) {
    state.componentBusy = busy;
    byId("component-check-btn").disabled = busy;
    byId("component-rollback-btn").disabled = busy || state.componentHistory.length === 0;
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
      jobStatusEl.textContent = job.status;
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
      await refreshComponentsStatus();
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

  byId("component-check-btn").addEventListener("click", async () => {
    byId("component-rollback-confirm").classList.add("hidden");
    state.pendingRollbackId = "";
    setComponentBusy(true);
    setComponentFeedback("已提交上游检查任务，正在等待沙箱自检结果…", "muted");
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
    if (!releaseId) {
      setComponentFeedback("请选择一个历史稳定组件快照", "error");
      return;
    }
    const target = state.componentHistory.find((item) => item.id === releaseId);
    state.pendingRollbackId = releaseId;
    const summary = target
      ? `${releaseId}（Codex ${target.codex_version} / Claude ${target.claude_version}）`
      : releaseId;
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

  function renderRecentDeployments(items) {
    const tbody = byId("recent-deployments-body");
    if (!tbody) return;
    tbody.replaceChildren();
    if (!Array.isArray(items) || items.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty";
      td.textContent = "暂无部署记录";
      tr.append(td);
      tbody.append(tr);
      return;
    }
    items.forEach((item) => {
      const tr = document.createElement("tr");

      const tdTime = document.createElement("td");
      tdTime.className = "mono";
      tdTime.textContent = formatTimestamp(item.created_at);

      const tdId = document.createElement("td");
      tdId.className = "mono";
      tdId.textContent = item.id;

      const tdVer = document.createElement("td");
      tdVer.className = "mono";
      tdVer.textContent = `v${item.gateway_version}`;

      const tdStatus = document.createElement("td");
      const pill = document.createElement("span");
      pill.className = statusPillClass(item.status);
      pill.textContent = item.status;
      tdStatus.append(pill);

      const tdSummary = document.createElement("td");
      tdSummary.className = "summary-cell";
      if (item.legacy) {
        const legacyTag = document.createElement("span");
        legacyTag.className = "pill pill-legacy";
        legacyTag.textContent = "v2 历史";
        tdSummary.append(legacyTag);
      }
      tdSummary.append(document.createTextNode(item.error_summary || item.last_stage_label || ""));

      tr.append(tdTime, tdId, tdVer, tdStatus, tdSummary);
      tbody.append(tr);
    });
  }

  async function refreshRecentDeployments() {
    try {
      const data = await api("/api/deployments");
      renderRecentDeployments(data.deployments || []);
    } catch (_) {
      // keep existing rows on transient failure
    }
  }

  function botStatus(text, mode = "ok") {
    const box = byId("bot-status");
    box.className = `status-box${mode === "ok" ? "" : ` ${mode}`}`;
    box.textContent = text;
  }

  async function pollBinding() {
    try {
      const data = await api("/api/telegram/bind");
      if (data.bound) {
        state.bound = true;
        clearInterval(state.bindingTimer);
        state.bindingTimer = null;
        botStatus(
          `✓ Telegram Bot 验证成功  @${data.bot.username}\n✓ User ID 已识别  ${data.user_id}\n✓ Chat ID 已识别  ${data.chat_id}`
        );
        byId("generate").disabled = false;
      } else if (data.verified) {
        botStatus(
          `✓ @${data.bot.username} (${data.bot.id})\n→ 请在 Telegram 中给 @${data.bot.username} 发送 ${data.start_command}`,
          "waiting"
        );
      }
    } catch (exc) {
      clearInterval(state.bindingTimer);
      state.bindingTimer = null;
      botStatus(exc.message, "failed");
    }
  }

  byId("verify-bot").addEventListener("click", async () => {
    const token = byId("bot-token").value.trim();
    if (!token) {
      botStatus("请输入 Telegram Bot Token", "failed");
      return;
    }
    const button = byId("verify-bot");
    button.disabled = true;
    state.bound = false;
    byId("generate").disabled = true;
    botStatus("正在验证 Telegram Bot…", "waiting");
    try {
      const data = await api("/api/telegram/verify", {
        method: "POST",
        body: JSON.stringify({ bot_token: token }),
      });
      state.verifiedToken = token;
      botStatus(
        `✓ ${data.bot.name}  @${data.bot.username}\n✓ Bot ID  ${data.bot.id}\n→ 请在 Telegram 中发送 ${data.start_command}`,
        "waiting"
      );
      clearInterval(state.bindingTimer);
      state.bindingTimer = setInterval(pollBinding, 2200);
      await pollBinding();
    } catch (exc) {
      botStatus(exc.message, "failed");
    } finally {
      button.disabled = false;
    }
  });

  byId("bot-token").addEventListener("input", (event) => {
    if (event.target.value.trim() !== state.verifiedToken) {
      state.bound = false;
      byId("generate").disabled = true;
      if (state.verifiedToken) botStatus("Bot Token 已改变，请重新验证。", "waiting");
    }
  });

  let uploadedPrompt = null;
  function codexPromptText() {
    return uploadedPrompt === null ? byId("codex-pre-instructions").value : uploadedPrompt;
  }

  function updateCodexPromptCount() {
    const text = codexPromptText();
    const bytes = new TextEncoder().encode(text).length;
    byId("codex-prompt-count").textContent = `${Array.from(text).length} 字符 · ${bytes} / 131072 字节`;
    byId("codex-pre-instructions").setCustomValidity(bytes > 131072 ? "内容不能超过 128 KiB" : "");
  }

  byId("codex-pre-instructions").addEventListener("input", () => {
    uploadedPrompt = null;
    updateCodexPromptCount();
  });

  byId("codex-prompt-file").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".txt") || file.size > 131072) {
      event.target.value = "";
      byId("form-error").textContent = "只接受不超过 128 KiB 的 .txt 文件";
      return;
    }
    try {
      const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
      const value = decoder.decode(await file.arrayBuffer());
      if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value)) {
        throw new Error("TXT 包含非文本控制字符");
      }
      if (value === "" || value === "\ufeff") {
        throw new Error("TXT 文件为空，原内容未修改");
      }
      uploadedPrompt = value;
      byId("codex-pre-instructions").value = value;
      updateCodexPromptCount();
      byId("form-error").textContent = "";
    } catch (exc) {
      event.target.value = "";
      byId("form-error").textContent = `TXT 读取失败：${exc.message}`;
    }
  });
  updateCodexPromptCount();

  byId("custom-plan").addEventListener("change", (event) => {
    byId("plan-row").classList.toggle("hidden", !event.target.checked);
  });

  byId("effort").addEventListener("change", () => {
    if (!byId("custom-plan").checked) byId("plan-effort").value = byId("effort").value;
  });

  byId("deploy-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = byId("form-error");
    error.textContent = "";
    if (!state.bound) {
      error.textContent = "请先完成 Telegram 绑定";
      return;
    }
    const button = byId("generate");
    button.disabled = true;
    try {
      const data = await api("/api/deployments", {
        method: "POST",
        body: JSON.stringify({
          base_url: byId("base-url").value,
          api_key: byId("api-key").value,
          model: byId("model").value || "gpt-5.6-sol",
          reasoning_effort: byId("effort").value,
          plan_reasoning_effort: byId("custom-plan").checked ? byId("plan-effort").value : null,
          codex_pre_instructions_enabled: byId("codex-prompt-enabled").checked,
          codex_pre_instructions: codexPromptText(),
          claude_base_url: byId("claude-base-url").value,
          claude_api_key: byId("claude-api-key").value,
          claude_model: byId("claude-model").value || "sonnet",
          claude_effort: byId("claude-effort").value,
        }),
      });
      byId("api-key").value = "";
      byId("claude-api-key").value = "";
      byId("codex-pre-instructions").value = "";
      uploadedPrompt = null;
      byId("codex-prompt-file").value = "";
      updateCodexPromptCount();
      byId("bot-token").value = "";
      state.verifiedToken = "";
      state.deploymentId = data.id;
      byId("deployment-id").textContent = `#${data.id}`;
      byId("command").textContent = data.command;
      byId("deployment-expiry").textContent = `有效期至 ${formatTimestamp(data.expires_at)}`;
      byId("deployment").classList.remove("hidden");
      byId("deployment").scrollIntoView({ behavior: "smooth", block: "start" });
      clearInterval(state.deploymentTimer);
      state.deploymentTimer = setInterval(pollDeployment, 2000);
      await pollDeployment();
      await refreshRecentDeployments();
    } catch (exc) {
      error.textContent = exc.message;
      button.disabled = false;
    }
  });

  const stageNames = {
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

  async function pollDeployment() {
    if (!state.deploymentId) return;
    try {
      const data = await api(`/api/deployments/${state.deploymentId}`);
      const list = byId("progress-list");
      list.replaceChildren(
        ...data.progress.map((item) => {
          const li = document.createElement("li");
          li.className = "done";
          const label = item.label || stageNames[item.stage] || item.stage;
          li.textContent = `${label}${item.detail ? ` · ${item.detail}` : ""}`;
          return li;
        })
      );
      byId("deployment-state").textContent = `状态：${data.status}${data.error ? ` · ${data.error}` : ""}`;
      if (["SUCCESS", "FAILED", "EXPIRED"].includes(data.status)) {
        clearInterval(state.deploymentTimer);
        state.deploymentTimer = null;
        await refreshRecentDeployments();
      }
    } catch (exc) {
      byId("deployment-state").textContent = exc.message;
    }
  }

  byId("copy-command").addEventListener("click", async () => {
    const text = byId("command").textContent;
    const btn = byId("copy-command");
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = "已复制";
    } catch (_) {
      btn.textContent = "请手动复制";
    }
    setTimeout(() => {
      btn.textContent = "复制命令";
    }, 1500);
  });

  byId("logout").addEventListener("click", async () => {
    await api("/api/logout", { method: "POST" });
    location.reload();
  });

  document.querySelectorAll("[data-time]").forEach((node) => {
    node.textContent = formatTimestamp(node.dataset.time);
  });

  refreshComponentsStatus().catch(() => {});
})();
