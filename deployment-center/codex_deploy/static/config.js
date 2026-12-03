(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const byId = (id) => document.getElementById(id);

  const state = {
    codex: [],
    claude: [],
    selectedItem: { codex: null, claude: null },
    valid: { codex: true, claude: true },
    validateSeq: { codex: 0, claude: 0 },
    validateTimers: { codex: null, claude: null },
    pendingRollback: { codex: null, claude: null },
  };

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.method && options.method !== "GET") headers["X-CSRF-Token"] = csrf;
    if (options.body) headers["Content-Type"] = "application/json";
    const response = await fetch(`${prefix}${path}`, { ...options, headers });
    const data = await response.json().catch(() => ({}));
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

  function setToast(message, isError = false) {
    const el = byId("config-error");
    el.textContent = message;
    el.className = `config-toast${isError ? " is-error" : ""}`;
  }

  function formatTime(ts) {
    if (!ts) return "";
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return "";
    return new Date(num * 1000).toLocaleString();
  }

  function renderValidationState(engine, valid, errors) {
    state.valid[engine] = Boolean(valid);
    const badge = byId(`${engine}-valid`);
    const list = byId(`${engine}-valid-errors`);
    if (valid) {
      badge.className = "pill pill-success valid-state";
      badge.textContent = "v3.0 校验通过";
      list.replaceChildren();
      list.classList.add("hidden");
    } else {
      badge.className = "pill pill-danger valid-state";
      badge.textContent = `校验失败 (${errors.length})`;
      list.replaceChildren(
        ...errors.map((err) => {
          const li = document.createElement("li");
          li.textContent = err;
          return li;
        })
      );
      list.classList.remove("hidden");
    }
  }

  async function validateNow(engine) {
    const seq = ++state.validateSeq[engine];
    const badge = byId(`${engine}-valid`);
    badge.className = "pill pill-warning valid-state";
    badge.textContent = "校验中…";
    try {
      const result = await api("/api/config/templates/validate", {
        method: "POST",
        body: JSON.stringify({ engine, content: byId(engine).value }),
      });
      if (seq !== state.validateSeq[engine]) return result;
      renderValidationState(engine, result.valid, result.errors || []);
      return result;
    } catch (exc) {
      if (seq === state.validateSeq[engine]) {
        renderValidationState(engine, false, [exc.message || "校验请求失败"]);
      }
      return { valid: false, errors: [exc.message || "校验请求失败"] };
    }
  }

  function scheduleValidate(engine) {
    if (state.validateTimers[engine] !== null) {
      clearTimeout(state.validateTimers[engine]);
    }
    state.validateTimers[engine] = setTimeout(() => {
      state.validateTimers[engine] = null;
      validateNow(engine);
    }, 240);
  }

  function formatOptionLabel(item, isCurrent) {
    if (item.version === 0) {
      return "v0 · v3.0 权威默认模板";
    }
    const ts = formatTime(item.created_at);
    const timeSuffix = ts ? ` · ${ts}` : "";
    if (item.schema_era === "v2.4.1") {
      return `v${item.version} · v2.4.1 迁移留存（仅对比）${timeSuffix}`;
    }
    const roleTag = isCurrent ? "当前生效" : "v3.0 历史";
    const noteSuffix = item.note ? ` · ${item.note}` : "";
    return `v${item.version} · ${roleTag}${timeSuffix}${noteSuffix}`;
  }

  function renderHistory(engine) {
    const select = byId(`${engine}-history`);
    const prevValue = select.value;
    select.replaceChildren();
    const list = state[engine] || [];
    const hasV0 = list.some((item) => Number(item.version) === 0);

    list.forEach((item, index) => {
      const option = document.createElement("option");
      option.value = String(item.version);
      option.textContent = formatOptionLabel(item, index === 0);
      select.append(option);
    });

    if (!hasV0) {
      const defaultOpt = document.createElement("option");
      defaultOpt.value = "0";
      defaultOpt.textContent = "v0 · v3.0 权威默认模板";
      select.append(defaultOpt);
    }

    const available = Array.from(select.options).map((o) => o.value);
    if (prevValue && available.includes(prevValue)) {
      select.value = prevValue;
    } else if (select.options.length > 0) {
      select.value = select.options[0].value;
    }
  }

  function renderDiff(engine, item) {
    const box = byId(`${engine}-diff`);
    box.replaceChildren();
    if (!item) {
      box.textContent = "暂无历史版本可供对比。";
      return;
    }
    const header = document.createElement("span");
    header.className = "diff-header";
    const eraTag = item.schema_era ? ` [${item.schema_era}]` : "";
    header.textContent = `对比基准：v${item.version}${eraTag}${item.note ? ` · ${item.note}` : ""}  →  当前编辑器内容`;
    box.append(header);

    const currentLines = byId(engine).value.split("\n");
    const previousLines = String(item.content || "").split("\n");
    const maxLen = Math.max(currentLines.length, previousLines.length);
    let changes = 0;

    for (let i = 0; i < maxLen; i += 1) {
      const prevLine = previousLines[i];
      const currLine = currentLines[i];
      if (prevLine === currLine) {
        const span = document.createElement("span");
        span.className = "diff-line diff-ctx";
        span.textContent = `  ${currLine ?? ""}`;
        box.append(span);
      } else {
        if (prevLine !== undefined) {
          changes += 1;
          const del = document.createElement("span");
          del.className = "diff-line diff-del";
          del.textContent = `- ${prevLine}`;
          box.append(del);
        }
        if (currLine !== undefined) {
          changes += 1;
          const add = document.createElement("span");
          add.className = "diff-line diff-add";
          add.textContent = `+ ${currLine}`;
          box.append(add);
        }
      }
    }

    if (changes === 0) {
      const note = document.createElement("span");
      note.className = "diff-line diff-ctx";
      note.textContent = "（与当前编辑器内容完全一致）";
      box.prepend(note);
      box.prepend(header);
    }
  }

  async function showDiff(engine) {
    const version = byId(`${engine}-history`).value;
    if (version === "") return;
    const item = await api(`/api/config/templates/${engine}/${encodeURIComponent(version)}`);
    state.selectedItem[engine] = item;
    renderDiff(engine, item);
  }

  function hideRollbackConfirm(engine) {
    state.pendingRollback[engine] = null;
    byId(`${engine}-rollback-confirm`).classList.add("hidden");
  }

  async function load() {
    const data = await api("/api/config/templates");
    byId("manifest-version").textContent = `manifest v${data.manifest_version ?? "0"}`;
    for (const engine of ["codex", "claude"]) {
      state[engine] = data[engine] || [];
      renderHistory(engine);
      const latest = state[engine][0];
      if (latest) {
        byId(engine).value = latest.content;
        byId(`${engine}-version`).textContent = latest.version === 0 ? "默认 v0" : `当前生效 v${latest.version}`;
      } else {
        byId(`${engine}-version`).textContent = "默认 v0";
      }
      hideRollbackConfirm(engine);
      await validateNow(engine);
      await showDiff(engine);
    }
  }

  async function save(engine) {
    hideRollbackConfirm(engine);
    const btn = byId(`save-${engine}`);
    btn.disabled = true;
    try {
      const report = await validateNow(engine);
      if (!report.valid) {
        setToast(`${engine} 配置未通过 v3.0 校验，未保存：${(report.errors || []).join("；")}`, true);
        return;
      }
      const res = await api("/api/config/templates", {
        method: "POST",
        body: JSON.stringify({ engine, content: byId(engine).value }),
      });
      setToast(`✓ ${engine} 模板已保存为 v${res.version}（签名清单 v${res.manifest_version}）。`, false);
      await load();
    } catch (exc) {
      setToast(exc.message || `保存 ${engine} 模板失败`, true);
    } finally {
      btn.disabled = false;
    }
  }

  function promptRollback(engine) {
    const version = byId(`${engine}-history`).value;
    if (version === "") return;
    state.pendingRollback[engine] = version;
    const selected = state[engine].find((item) => String(item.version) === String(version));
    const eraNote = selected && selected.schema_era === "v2.4.1"
      ? "（注意：该版本为 v2.4.1 迁移留存模板，若不满足 v3.0 规范将被服务端拒绝）"
      : "";
    byId(`${engine}-rollback-confirm-text`).textContent =
      `确认将 ${engine} 模板回滚为 v${version} 并生成新签名版本？${eraNote}`;
    byId(`${engine}-rollback-confirm`).classList.remove("hidden");
  }

  async function executeRollback(engine) {
    const version = state.pendingRollback[engine] ?? byId(`${engine}-history`).value;
    hideRollbackConfirm(engine);
    if (version === null || version === "") return;
    const btn = byId(`rollback-${engine}`);
    btn.disabled = true;
    try {
      const res = await api(`/api/config/templates/${engine}/${encodeURIComponent(version)}/rollback`, {
        method: "POST",
        body: "{}",
      });
      setToast(
        `✓ ${engine} 已回滚自 v${res.rolled_back_from} 并发布新版本 v${res.version}（签名清单 v${res.manifest_version}）。`,
        false
      );
      await load();
    } catch (exc) {
      setToast(exc.message || `回滚 ${engine} 模板失败`, true);
    } finally {
      btn.disabled = false;
    }
  }

  for (const engine of ["codex", "claude"]) {
    byId(engine).addEventListener("input", () => {
      scheduleValidate(engine);
      if (state.selectedItem[engine]) {
        renderDiff(engine, state.selectedItem[engine]);
      }
    });
    byId(`${engine}-history`).addEventListener("change", () => {
      hideRollbackConfirm(engine);
      showDiff(engine).catch((exc) => setToast(exc.message, true));
    });
    byId(`save-${engine}`).addEventListener("click", () => {
      save(engine);
    });
    byId(`rollback-${engine}`).addEventListener("click", () => {
      promptRollback(engine);
    });
    byId(`${engine}-rollback-confirm-btn`).addEventListener("click", () => {
      executeRollback(engine);
    });
    byId(`${engine}-rollback-cancel-btn`).addEventListener("click", () => {
      hideRollbackConfirm(engine);
    });
  }

  const logoutBtn = byId("logout");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      try {
        await api("/api/logout", { method: "POST" });
      } finally {
        location.reload();
      }
    });
  }

  load().catch((exc) => setToast(exc.message || "加载配置模板失败", true));
})();
