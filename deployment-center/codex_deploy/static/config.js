(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const byId = (id) => document.getElementById(id);

  const state = {
    activeEngine: "codex",
    baseline: { codex: "0.174.0", claude: "2.1.332" },
    codex: [],
    claude: [],
    legacyArchive: { codex: [], claude: [] },
    savedContent: { codex: "", claude: "" },
    activeVersion: { codex: 0, claude: 0 },
    diffBaseline: { codex: null, claude: null },
    diffManualOpen: { codex: null, claude: null },
    valid: { codex: true, claude: true },
    validateSeq: { codex: 0, claude: 0 },
    validateTimers: { codex: null, claude: null },
    pendingRollback: { codex: null, claude: null },
    toastTimer: null,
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

  /* Floating top-right toast */
  function hideToast() {
    if (state.toastTimer !== null) {
      clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    const box = byId("config-error");
    if (box) box.classList.add("hidden");
  }

  function setToast(message, kind = "success") {
    const box = byId("config-error");
    const textEl = byId("config-error-text");
    if (!box || !textEl) return;
    if (state.toastTimer !== null) {
      clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    textEl.textContent = String(message || "");
    const variant = kind === true || kind === "error"
      ? " is-error"
      : kind === "info"
        ? " is-info"
        : "";
    box.className = `floating-toast${variant}`;
    const timeoutMs = variant === " is-error" ? 7000 : 4500;
    state.toastTimer = setTimeout(hideToast, timeoutMs);
  }

  byId("toast-close").addEventListener("click", hideToast);

  function formatTime(ts) {
    if (!ts) return "";
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return "";
    return new Date(num * 1000).toLocaleString("zh-CN", { hour12: false });
  }

  /* Workspace tab switching */
  function switchTab(engine) {
    state.activeEngine = engine;
    for (const key of ["codex", "claude"]) {
      const active = key === engine;
      const tab = byId(`tab-${key}`);
      const pane = byId(`pane-${key}`);
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
      pane.classList.toggle("hidden", !active);
    }
    const badge = byId("workspace-baseline-badge");
    if (badge) {
      badge.textContent =
        engine === "codex"
          ? `Codex ${state.baseline.codex}+`
          : `Claude Code ${state.baseline.claude}+`;
    }
    syncEditorScroll(engine);
  }

  byId("tab-codex").addEventListener("click", () => switchTab("codex"));
  byId("tab-claude").addEventListener("click", () => switchTab("claude"));

  /* Managed fields rendering */
  function renderManagedFields(managed) {
    for (const engine of ["codex", "claude"]) {
      const list = byId(`${engine}-managed-list`);
      if (!list) continue;
      const items = managed && Array.isArray(managed[engine]) ? managed[engine] : [];
      list.replaceChildren(
        ...items.map((entry) => {
          const li = document.createElement("li");
          const code = document.createElement("code");
          code.className = "mono";
          code.textContent = entry.field || "";
          li.append(code, document.createTextNode(entry.description || ""));
          return li;
        })
      );
    }
  }

  /* Pure-native DOM-safe syntax highlighters */
  function appendSpan(parent, cls, text) {
    if (!text) return;
    if (!cls) {
      parent.append(document.createTextNode(text));
      return;
    }
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = text;
    parent.append(span);
  }

  function highlightTomlValue(frag, rawVal) {
    let i = 0;
    const n = rawVal.length;
    while (i < n) {
      const ch = rawVal[i];
      if (ch === "#") {
        appendSpan(frag, "tok-comment", rawVal.slice(i));
        return;
      }
      if (ch === '"' || ch === "'") {
        let j = i + 1;
        while (j < n) {
          if (ch === '"' && rawVal[j] === "\\") {
            j += 2;
            continue;
          }
          if (rawVal[j] === ch) {
            j += 1;
            break;
          }
          j += 1;
        }
        appendSpan(frag, "tok-string", rawVal.slice(i, j));
        i = j;
        continue;
      }
      if ("[]{},=".includes(ch)) {
        appendSpan(frag, "tok-punct", ch);
        i += 1;
        continue;
      }
      const rest = rawVal.slice(i);
      const boolMatch = rest.match(/^(?:true|false)(?![A-Za-z0-9_-])/);
      if (boolMatch) {
        appendSpan(frag, "tok-bool", boolMatch[0]);
        i += boolMatch[0].length;
        continue;
      }
      const numMatch = rest.match(/^[+-]?(?:\d[\d_]*(?:\.\d[\d_]*)?)(?![A-Za-z0-9_])/);
      if (numMatch) {
        appendSpan(frag, "tok-number", numMatch[0]);
        i += numMatch[0].length;
        continue;
      }
      const wordMatch = rest.match(/^[^\s#"'[\]{},=]+/);
      if (wordMatch) {
        appendSpan(frag, "", wordMatch[0]);
        i += wordMatch[0].length;
        continue;
      }
      appendSpan(frag, "", ch);
      i += 1;
    }
  }

  function buildTomlFragment(source) {
    const frag = document.createDocumentFragment();
    const lines = source.split("\n");
    lines.forEach((line, idx) => {
      if (idx > 0) frag.append(document.createTextNode("\n"));
      const trimmed = line.trimStart();
      const leadLen = line.length - trimmed.length;
      if (leadLen > 0) frag.append(document.createTextNode(line.slice(0, leadLen)));

      if (trimmed.startsWith("#")) {
        appendSpan(frag, "tok-comment", trimmed);
        return;
      }
      if (trimmed.startsWith("[")) {
        const commentIdx = trimmed.indexOf("#");
        if (commentIdx >= 0) {
          appendSpan(frag, "tok-section", trimmed.slice(0, commentIdx));
          appendSpan(frag, "tok-comment", trimmed.slice(commentIdx));
        } else {
          appendSpan(frag, "tok-section", trimmed);
        }
        return;
      }
      const eqMatch = trimmed.match(/^([A-Za-z0-9_.-]+|"[^"]*"|'[^']*')(\s*=\s*)(.*)$/);
      if (eqMatch) {
        appendSpan(frag, "tok-key", eqMatch[1]);
        appendSpan(frag, "tok-punct", eqMatch[2]);
        highlightTomlValue(frag, eqMatch[3]);
        return;
      }
      highlightTomlValue(frag, trimmed);
    });
    if (source.endsWith("\n") || source.length === 0) {
      frag.append(document.createTextNode(" "));
    }
    return frag;
  }

  function buildJsonFragment(source) {
    const frag = document.createDocumentFragment();
    const tokenRe =
      /("(?:\\u[0-9a-fA-F]{4}|\\[^u]|[^\\"])*")(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|[{}\[\],:]/g;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(source)) !== null) {
      if (match.index > lastIndex) {
        frag.append(document.createTextNode(source.slice(lastIndex, match.index)));
      }
      const full = match[0];
      if (match[1] !== undefined) {
        if (match[2] !== undefined) {
          appendSpan(frag, "tok-json-key", match[1]);
          appendSpan(frag, "tok-punct", match[2]);
        } else {
          appendSpan(frag, "tok-string", match[1]);
        }
      } else if (full === "true" || full === "false" || full === "null") {
        appendSpan(frag, "tok-bool", full);
      } else if ("{}[],:".includes(full)) {
        appendSpan(frag, "tok-punct", full);
      } else {
        appendSpan(frag, "tok-number", full);
      }
      lastIndex = tokenRe.lastIndex;
    }
    if (lastIndex < source.length) {
      frag.append(document.createTextNode(source.slice(lastIndex)));
    }
    if (source.endsWith("\n") || source.length === 0) {
      frag.append(document.createTextNode(" "));
    }
    return frag;
  }

  /* Editor gutter, highlight, scroll sync, cursor, dirty indicators */
  function setEditorContent(engine, content) {
    const ta = byId(engine);
    if (!ta) return;
    ta.value = String(content || "");
    ta.selectionStart = 0;
    ta.selectionEnd = 0;
    ta.scrollTop = 0;
    ta.scrollLeft = 0;
  }

  function syncEditorScroll(engine) {
    const ta = byId(engine);
    const gutter = byId(`${engine}-gutter`);
    const highlight = byId(`${engine}-highlight`);
    if (!ta || !gutter || !highlight) return;
    gutter.scrollTop = ta.scrollTop;
    highlight.scrollTop = ta.scrollTop;
    highlight.scrollLeft = ta.scrollLeft;
  }

  function updateCursorInfo(engine) {
    const ta = byId(engine);
    const cursorEl = byId(`${engine}-cursor`);
    if (!ta || !cursorEl) return;
    const pos = ta.selectionStart || 0;
    const before = ta.value.slice(0, pos);
    const lines = before.split("\n");
    const row = lines.length;
    const col = lines[lines.length - 1].length + 1;
    cursorEl.textContent = `行 ${row}, 列 ${col}`;
  }

  function updateDirtyIndicator(engine) {
    const ta = byId(engine);
    const isDirty = ta.value !== state.savedContent[engine];
    const dot = byId(`${engine}-dirty-dot`);
    const label = byId(`${engine}-dirty-text`);
    if (dot) dot.classList.toggle("hidden", !isDirty);
    if (label) label.classList.toggle("hidden", !isDirty);
  }

  function renderEditorSurface(engine) {
    const ta = byId(engine);
    const gutter = byId(`${engine}-gutter`);
    const highlightCode = byId(`${engine}-highlight`).querySelector("code");
    const statsEl = byId(`${engine}-stats`);
    const text = ta.value;
    const lineCount = text.split("\n").length;

    const nums = [];
    for (let i = 1; i <= lineCount; i += 1) {
      nums.push(String(i));
    }
    gutter.textContent = nums.join("\n");

    const frag = engine === "codex" ? buildTomlFragment(text) : buildJsonFragment(text);
    highlightCode.replaceChildren(frag);

    if (statsEl) {
      statsEl.textContent = `${lineCount} 行 · ${Array.from(text).length} 字符`;
    }
    updateCursorInfo(engine);
    updateDirtyIndicator(engine);
    syncEditorScroll(engine);
  }

  /* Validation */
  function renderValidationState(engine, valid, errors) {
    state.valid[engine] = Boolean(valid);
    const badge = byId(`${engine}-valid`);
    const list = byId(`${engine}-valid-errors`);
    if (valid) {
      badge.className = "pill pill-success valid-state";
      badge.textContent = "v3.1 校验通过";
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

  /* True LCS (Longest Common Subsequence) line diff with context folding */
  function splitLines(text) {
    const normalized = String(text || "").replace(/\r\n/g, "\n");
    if (normalized === "") return [];
    const lines = normalized.split("\n");
    if (lines.length > 0 && lines[lines.length - 1] === "") {
      lines.pop();
    }
    return lines;
  }

  function computeLcsDiff(oldText, newText) {
    const a = splitLines(oldText);
    const b = splitLines(newText);

    let prefixLen = 0;
    while (prefixLen < a.length && prefixLen < b.length && a[prefixLen] === b[prefixLen]) {
      prefixLen += 1;
    }

    let suffixLen = 0;
    while (
      suffixLen < a.length - prefixLen &&
      suffixLen < b.length - prefixLen &&
      a[a.length - 1 - suffixLen] === b[b.length - 1 - suffixLen]
    ) {
      suffixLen += 1;
    }

    const ops = [];
    for (let i = 0; i < prefixLen; i += 1) {
      ops.push({ type: "eq", oldNo: i + 1, newNo: i + 1, text: a[i] });
    }

    const midA = a.slice(prefixLen, a.length - suffixLen);
    const midB = b.slice(prefixLen, b.length - suffixLen);
    const m = midA.length;
    const n = midB.length;

    if (m > 0 || n > 0) {
      if (m * n <= 250000) {
        const dp = Array.from({ length: m + 1 }, () => new Uint32Array(n + 1));
        for (let i = m - 1; i >= 0; i -= 1) {
          for (let j = n - 1; j >= 0; j -= 1) {
            if (midA[i] === midB[j]) {
              dp[i][j] = dp[i + 1][j + 1] + 1;
            } else {
              dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
            }
          }
        }
        let i = 0;
        let j = 0;
        while (i < m && j < n) {
          if (midA[i] === midB[j]) {
            ops.push({
              type: "eq",
              oldNo: prefixLen + i + 1,
              newNo: prefixLen + j + 1,
              text: midA[i],
            });
            i += 1;
            j += 1;
          } else if (dp[i + 1][j] >= dp[i][j + 1]) {
            ops.push({ type: "del", oldNo: prefixLen + i + 1, newNo: null, text: midA[i] });
            i += 1;
          } else {
            ops.push({ type: "add", oldNo: null, newNo: prefixLen + j + 1, text: midB[j] });
            j += 1;
          }
        }
        while (i < m) {
          ops.push({ type: "del", oldNo: prefixLen + i + 1, newNo: null, text: midA[i] });
          i += 1;
        }
        while (j < n) {
          ops.push({ type: "add", oldNo: null, newNo: prefixLen + j + 1, text: midB[j] });
          j += 1;
        }
      } else {
        for (let i = 0; i < m; i += 1) {
          ops.push({ type: "del", oldNo: prefixLen + i + 1, newNo: null, text: midA[i] });
        }
        for (let j = 0; j < n; j += 1) {
          ops.push({ type: "add", oldNo: null, newNo: prefixLen + j + 1, text: midB[j] });
        }
      }
    }

    for (let k = 0; k < suffixLen; k += 1) {
      const aIdx = a.length - suffixLen + k;
      const bIdx = b.length - suffixLen + k;
      ops.push({ type: "eq", oldNo: aIdx + 1, newNo: bIdx + 1, text: a[aIdx] });
    }

    let added = 0;
    let removed = 0;
    ops.forEach((op) => {
      if (op.type === "add") added += 1;
      if (op.type === "del") removed += 1;
    });
    return { ops, added, removed };
  }

  function foldDiffOps(ops, contextRadius = 3) {
    const keep = new Uint8Array(ops.length);
    for (let i = 0; i < ops.length; i += 1) {
      if (ops[i].type !== "eq") {
        const start = Math.max(0, i - contextRadius);
        const end = Math.min(ops.length - 1, i + contextRadius);
        for (let k = start; k <= end; k += 1) {
          keep[k] = 1;
        }
      }
    }
    const display = [];
    let i = 0;
    while (i < ops.length) {
      if (keep[i]) {
        display.push(ops[i]);
        i += 1;
      } else {
        let j = i;
        while (j < ops.length && !keep[j]) j += 1;
        const hiddenCount = j - i;
        if (hiddenCount <= 2) {
          for (let k = i; k < j; k += 1) display.push(ops[k]);
        } else {
          display.push({ type: "fold", count: hiddenCount });
        }
        i = j;
      }
    }
    return display;
  }

  function setDiffVisibility(engine, visible) {
    const panel = byId(`${engine}-diff-panel`);
    const toggleBtn = byId(`diff-toggle-${engine}`);
    if (!panel || !toggleBtn) return;
    panel.classList.toggle("hidden", !visible);
    toggleBtn.setAttribute("aria-expanded", visible ? "true" : "false");
  }

  function renderDiff(engine) {
    const baseline = state.diffBaseline[engine];
    const diffEl = byId(`${engine}-diff`);
    const titleEl = byId(`${engine}-diff-title`);
    const statsEl = byId(`${engine}-diff-stats`);
    diffEl.replaceChildren();
    statsEl.replaceChildren();

    if (!baseline) {
      setDiffVisibility(engine, false);
      return;
    }

    const baseLabel = baseline.label || `v${baseline.version}`;
    titleEl.textContent = `差异对比：${baseLabel} → 当前编辑器`;

    const { ops, added, removed } = computeLcsDiff(baseline.content, byId(engine).value);
    const hasChanges = added > 0 || removed > 0;

    if (!hasChanges) {
      const sameSpan = document.createElement("span");
      sameSpan.className = "diff-stat-same";
      sameSpan.textContent = "内容完全一致（0 变更）";
      statsEl.append(sameSpan);

      const note = document.createElement("div");
      note.className = "diff-empty-note";
      note.textContent = `当前编辑器内容与 ${baseLabel} 完全一致，暂无差异行。`;
      diffEl.append(note);

      const shouldShow = state.diffManualOpen[engine] === true;
      setDiffVisibility(engine, shouldShow);
      return;
    }

    const addBadge = document.createElement("span");
    addBadge.className = "diff-stat-add";
    addBadge.textContent = `+${added}`;
    const delBadge = document.createElement("span");
    delBadge.className = "diff-stat-del";
    delBadge.textContent = `-${removed}`;
    statsEl.append(addBadge, delBadge);

    const folded = foldDiffOps(ops, 3);
    const frag = document.createDocumentFragment();
    folded.forEach((row) => {
      if (row.type === "fold") {
        const foldEl = document.createElement("div");
        foldEl.className = "diff-fold";
        foldEl.textContent = `··· 已折叠 ${row.count} 行未变更内容 ···`;
        frag.append(foldEl);
        return;
      }
      const lineEl = document.createElement("div");
      lineEl.className = `diff-row diff-${row.type === "eq" ? "ctx" : row.type}`;

      const oldLn = document.createElement("span");
      oldLn.className = "diff-ln";
      oldLn.textContent = row.oldNo !== null ? String(row.oldNo) : "";

      const newLn = document.createElement("span");
      newLn.className = "diff-ln";
      newLn.textContent = row.newNo !== null ? String(row.newNo) : "";

      const sign = document.createElement("span");
      sign.className = "diff-sign";
      sign.textContent = row.type === "add" ? "+" : row.type === "del" ? "-" : " ";

      const code = document.createElement("span");
      code.className = "diff-code";
      code.textContent = row.text;

      lineEl.append(oldLn, newLn, sign, code);
      frag.append(lineEl);
    });
    diffEl.append(frag);

    const shouldShow = state.diffManualOpen[engine] !== false;
    setDiffVisibility(engine, shouldShow);
  }

  /* History select with optgroups & legacy archive */
  function formatOptionLabel(item, isCurrent) {
    if (Number(item.version) === 0) {
      return `v0 · ${item.note || "v3.1 权威默认模板"}${isCurrent ? "（当前）" : ""}`;
    }
    const ts = formatTime(item.created_at);
    const parts = [`v${item.version}`];
    if (isCurrent) parts.push("当前生效");
    if (item.note) parts.push(item.note);
    if (ts) parts.push(ts);
    return parts.join(" · ");
  }

  function renderHistory(engine, selectActive = false) {
    const select = byId(`${engine}-history`);
    const prevValue = select.value;
    select.replaceChildren();

    const list = state[engine] || [];
    const archives = state.legacyArchive[engine] || [];
    const hasV0 = list.some((item) => Number(item.version) === 0);

    const historyGroup = document.createElement("optgroup");
    historyGroup.label = "版本历史";

    list.forEach((item, index) => {
      const opt = document.createElement("option");
      opt.value = String(item.version);
      opt.textContent = formatOptionLabel(item, index === 0);
      historyGroup.append(opt);
    });

    if (!hasV0) {
      const defaultOpt = document.createElement("option");
      defaultOpt.value = "0";
      defaultOpt.textContent = "v0 · v3.1 权威默认模板";
      historyGroup.append(defaultOpt);
    }
    select.append(historyGroup);

    if (archives.length > 0) {
      const legacyGroup = document.createElement("optgroup");
      legacyGroup.label = "归档旧模板";
      archives.forEach((arch) => {
        const opt = document.createElement("option");
        opt.value = `legacy:${arch.id}`;
        const ts = formatTime(arch.archived_at || arch.created_at);
        const parts = [`归档 v${arch.original_version}`];
        if (arch.reason) parts.push(arch.reason);
        if (ts) parts.push(ts);
        opt.textContent = parts.join(" · ");
        legacyGroup.append(opt);
      });
      select.append(legacyGroup);
    }

    const available = Array.from(select.options).map((o) => o.value);
    const activeVal = String(state.activeVersion[engine]);
    if (selectActive && available.includes(activeVal)) {
      select.value = activeVal;
    } else if (!selectActive && prevValue && available.includes(prevValue)) {
      select.value = prevValue;
    } else if (select.options.length > 0) {
      select.value = select.options[0].value;
    }
    syncRollbackButton(engine);
  }

  function syncRollbackButton(engine) {
    const select = byId(`${engine}-history`);
    const btn = byId(`rollback-${engine}`);
    const hint = byId(`${engine}-rollback-hint`);
    if (!select || !btn || !hint) return;
    const val = select.value;

    if (!val) {
      btn.disabled = true;
      hint.textContent = "";
      hint.classList.add("hidden");
      return;
    }
    if (val.startsWith("legacy:")) {
      btn.disabled = true;
      hint.textContent = "归档旧模板仅供载入编辑或对比 Diff，请按 v3.1 规则校验通过后保存发布。";
      hint.classList.remove("hidden");
      return;
    }
    if (String(state.activeVersion[engine]) === String(val)) {
      btn.disabled = true;
      hint.textContent = "当前已生效该版本，请选择其他历史版本执行回滚。";
      hint.classList.remove("hidden");
      return;
    }
    btn.disabled = false;
    hint.textContent = "";
    hint.classList.add("hidden");
  }

  async function fetchSelectedItem(engine) {
    const val = byId(`${engine}-history`).value;
    if (!val) return null;
    if (val.startsWith("legacy:")) {
      const archiveId = val.slice("legacy:".length);
      const item = await api(
        `/api/config/templates/legacy/${engine}/${encodeURIComponent(archiveId)}`
      );
      return {
        ...item,
        isLegacy: true,
        label: `归档旧模板 v${item.original_version}`,
      };
    }
    const item = await api(`/api/config/templates/${engine}/${encodeURIComponent(val)}`);
    return {
      ...item,
      isLegacy: false,
      label: item.version === 0
        ? "v0 · v3.1 权威默认模板"
        : `v${item.version}${item.note ? ` · ${item.note}` : ""}`,
    };
  }

  async function refreshDiffBaselineFromSelect(engine, resetManual = true) {
    const item = await fetchSelectedItem(engine);
    state.diffBaseline[engine] = item;
    if (resetManual) {
      state.diffManualOpen[engine] = null;
    }
    renderDiff(engine);
  }

  function hideRollbackConfirm(engine) {
    state.pendingRollback[engine] = null;
    byId(`${engine}-rollback-confirm`).classList.add("hidden");
  }

  /* Initial & post-mutation load */
  async function load() {
    const data = await api("/api/config/templates");
    byId("manifest-version").textContent = `Manifest v${data.manifest_version ?? "0"}`;
    if (data.baseline) {
      state.baseline = {
        codex: data.baseline.codex || state.baseline.codex,
        claude: data.baseline.claude || state.baseline.claude,
      };
    }
    state.legacyArchive = {
      codex: (data.legacy_archive && data.legacy_archive.codex) || [],
      claude: (data.legacy_archive && data.legacy_archive.claude) || [],
    };
    renderManagedFields(data.managed_fields);

    for (const engine of ["codex", "claude"]) {
      state[engine] = data[engine] || [];
      const latest = state[engine][0];
      const latestVer = latest ? Number(latest.version) : 0;
      const latestContent = latest ? String(latest.content || "") : "";

      state.activeVersion[engine] = latestVer;
      state.savedContent[engine] = latestContent;
      setEditorContent(engine, latestContent);
      byId(`${engine}-version`).textContent = latestVer === 0 ? "默认 v0" : `v${latestVer}`;

      renderHistory(engine, true);
      hideRollbackConfirm(engine);
      renderEditorSurface(engine);

      state.diffBaseline[engine] = {
        version: latestVer,
        content: latestContent,
        label: latestVer === 0 ? "当前生效 v0（默认）" : `当前生效 v${latestVer}`,
      };
      state.diffManualOpen[engine] = null;
      renderDiff(engine);
      await validateNow(engine);
    }

    switchTab(state.activeEngine);
  }

  /* Formatting helper */
  function formatEditorContent(engine) {
    const ta = byId(engine);
    const raw = ta.value;
    if (engine === "claude") {
      try {
        const parsed = JSON.parse(raw);
        ta.value = `${JSON.stringify(parsed, null, 2)}\n`;
      } catch (exc) {
        setToast(`JSON 格式解析失败，无法格式化：${exc.message}`, "error");
        return;
      }
    } else {
      const normalizedLines = raw.replace(/\r\n/g, "\n").split("\n").map((line) => line.replace(/[ \t]+$/, ""));
      const cleaned = [];
      let prevBlank = false;
      normalizedLines.forEach((line) => {
        const isBlank = line.trim() === "";
        const isSection = line.trimStart().startsWith("[");
        if (isSection && cleaned.length > 0 && !prevBlank) {
          cleaned.push("");
        }
        if (isBlank) {
          if (cleaned.length > 0 && !prevBlank) {
            cleaned.push("");
            prevBlank = true;
          }
        } else {
          cleaned.push(line);
          prevBlank = false;
        }
      });
      while (cleaned.length > 0 && cleaned[cleaned.length - 1] === "") {
        cleaned.pop();
      }
      ta.value = cleaned.length > 0 ? `${cleaned.join("\n")}\n` : "";
    }
    renderEditorSurface(engine);
    renderDiff(engine);
    scheduleValidate(engine);
    setToast(`已格式化 ${engine === "codex" ? "Codex config.toml" : "Claude settings.json"}。`, "info");
  }

  /* Load official v3.1 default template */
  async function resetToOfficialDefault(engine) {
    hideRollbackConfirm(engine);
    try {
      const res = await api(`/api/config/templates/default/${engine}`);
      setEditorContent(engine, res.content || "");
      state.diffBaseline[engine] = {
        version: state.activeVersion[engine],
        content: state.savedContent[engine],
        label: `当前生效 v${state.activeVersion[engine]}`,
      };
      state.diffManualOpen[engine] = null;
      renderEditorSurface(engine);
      renderDiff(engine);
      await validateNow(engine);
      setToast("已载入 v3.1 官方默认模板，核对差异后点击「保存并签名发布」生效。", "info");
    } catch (exc) {
      setToast(exc.message || "获取 v3.1 官方默认模板失败", "error");
    }
  }

  /* Save & sign new template revision */
  async function save(engine) {
    hideRollbackConfirm(engine);
    const btn = byId(`save-${engine}`);
    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "签发中…";
    try {
      const report = await validateNow(engine);
      if (!report.valid) {
        setToast(`${engine} 配置未通过 v3.1 校验，未保存：${(report.errors || []).join("；")}`, "error");
        return;
      }
      const noteInput = byId(`${engine}-note`);
      const note = noteInput ? noteInput.value.trim() : "";
      const res = await api("/api/config/templates", {
        method: "POST",
        body: JSON.stringify({ engine, content: byId(engine).value, note }),
      });
      if (noteInput) noteInput.value = "";
      setToast(
        `✓ ${engine} 模板已保存为 v${res.version}（Manifest v${res.manifest_version}，已 Ed25519 签名）。`,
        "success"
      );
      await load();
    } catch (exc) {
      setToast(exc.message || `保存 ${engine} 模板失败`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }

  /* Rollback flow */
  function promptRollback(engine) {
    const val = byId(`${engine}-history`).value;
    if (!val || val.startsWith("legacy:") || String(state.activeVersion[engine]) === String(val)) {
      syncRollbackButton(engine);
      return;
    }
    state.pendingRollback[engine] = val;
    byId(`${engine}-rollback-confirm-text`).textContent =
      `确认将 ${engine} 配置模板回滚为 v${val} 并签发新版本？`;
    byId(`${engine}-rollback-confirm`).classList.remove("hidden");
  }

  async function executeRollback(engine) {
    const version = state.pendingRollback[engine] ?? byId(`${engine}-history`).value;
    hideRollbackConfirm(engine);
    if (version === null || version === "" || String(version).startsWith("legacy:")) return;
    const btn = byId(`rollback-${engine}`);
    btn.disabled = true;
    try {
      const res = await api(`/api/config/templates/${engine}/${encodeURIComponent(version)}/rollback`, {
        method: "POST",
        body: "{}",
      });
      setToast(
        `✓ ${engine} 已回滚自 v${res.rolled_back_from} 并发布新版本 v${res.version}（Manifest v${res.manifest_version}）。`,
        "success"
      );
      await load();
    } catch (exc) {
      setToast(exc.message || `回滚 ${engine} 模板失败`, "error");
    } finally {
      syncRollbackButton(engine);
    }
  }

  /* Bind editor & toolbar listeners for both engines */
  for (const engine of ["codex", "claude"]) {
    const ta = byId(engine);

    ta.addEventListener("input", () => {
      renderEditorSurface(engine);
      scheduleValidate(engine);
      renderDiff(engine);
    });

    ta.addEventListener("scroll", () => syncEditorScroll(engine));
    ta.addEventListener("click", () => updateCursorInfo(engine));
    ta.addEventListener("keyup", () => updateCursorInfo(engine));
    ta.addEventListener("select", () => updateCursorInfo(engine));

    ta.addEventListener("keydown", (event) => {
      if (event.key === "Tab") {
        event.preventDefault();
        const start = ta.selectionStart;
        const end = ta.selectionEnd;
        const value = ta.value;
        ta.value = `${value.slice(0, start)}  ${value.slice(end)}`;
        ta.selectionStart = start + 2;
        ta.selectionEnd = start + 2;
        renderEditorSurface(engine);
        scheduleValidate(engine);
        renderDiff(engine);
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        save(engine);
      }
    });

    byId(`${engine}-history`).addEventListener("change", () => {
      hideRollbackConfirm(engine);
      syncRollbackButton(engine);
      refreshDiffBaselineFromSelect(engine, true).catch((exc) => setToast(exc.message, "error"));
    });

    byId(`load-${engine}`).addEventListener("click", async () => {
      hideRollbackConfirm(engine);
      try {
        const item = await fetchSelectedItem(engine);
        if (!item) return;
        setEditorContent(engine, item.content || "");
        state.diffBaseline[engine] = {
          version: state.activeVersion[engine],
          content: state.savedContent[engine],
          label: `当前生效 v${state.activeVersion[engine]}`,
        };
        state.diffManualOpen[engine] = null;
        renderEditorSurface(engine);
        renderDiff(engine);
        await validateNow(engine);
        setToast(`已将 ${item.label} 载入编辑器。`, "info");
      } catch (exc) {
        setToast(exc.message || "载入模板版本失败", "error");
      }
    });

    byId(`diff-toggle-${engine}`).addEventListener("click", () => {
      const panel = byId(`${engine}-diff-panel`);
      const nextOpen = panel.classList.contains("hidden");
      state.diffManualOpen[engine] = nextOpen;
      renderDiff(engine);
    });

    byId(`format-${engine}`).addEventListener("click", () => formatEditorContent(engine));
    byId(`reset-default-${engine}`).addEventListener("click", () => resetToOfficialDefault(engine));
    byId(`validate-${engine}`).addEventListener("click", async () => {
      const report = await validateNow(engine);
      if (report.valid) {
        setToast(`✓ ${engine} 配置符合 v3.1 规范。`, "success");
      } else {
        setToast(`校验未通过：${(report.errors || []).join("；")}`, "error");
      }
    });
    byId(`save-${engine}`).addEventListener("click", () => save(engine));
    byId(`rollback-${engine}`).addEventListener("click", () => promptRollback(engine));
    byId(`${engine}-rollback-confirm-btn`).addEventListener("click", () => executeRollback(engine));
    byId(`${engine}-rollback-cancel-btn`).addEventListener("click", () => hideRollbackConfirm(engine));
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

  load().catch((exc) => setToast(exc.message || "加载配置模板失败", "error"));
})();
