"use strict";
const find = (selector) => document.querySelector(selector);
const run = find("#run"), stopButton = find("#stop"), badge = find("#state");
const locale = document.documentElement.lang;
const token = find('meta[name="demo-token"]').content;
const terminal = new Set(["DONE", "ERROR", "INTERRUPTED", "CANCELLED"]);
let polling = 0, busy = false, stopped = false, navigate = 0;

document.cookie = `demo_lang=${locale}; Path=/; SameSite=Strict`;
async function request(path, post = false) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 7000);
  try {
    const response = await fetch(path, {
      method: post ? "POST" : "GET", cache: "no-store", signal: controller.signal,
      headers: post ? {"X-Demo-Token": token} : {},
    });
    if (response.status === 409) return null;
    if (!response.ok) throw new Error(String(response.status));
    return await response.json();
  } finally { clearTimeout(timeout); }
}
function paint(data) {
  const s = data.state.toLowerCase(), failed = terminal.has(data.state) && data.state !== "DONE";
  const state = failed ? "error" : s;
  badge.textContent = badge.dataset[state] || badge.dataset.running;
  badge.dataset.status = state;
  run.hidden = state !== "idle";
  run.disabled = busy || state !== "idle";
  find("#failed").hidden = !failed;
  const position = ["ready", "before", "patch", "after", "done"].indexOf(data.stage);
  find("#steps").querySelectorAll("li").forEach((li, index) => {
    const done = index === 0 ? Boolean(data.number) : position > index;
    const current = !done && state !== "idle" && index === position;
    li.className = done ? "done" : current ? (failed ? "failed" : "active") : "";
    li.querySelector(".bullet").textContent = done ? "✓" : (index + 1);
    if (current) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
  });
  const original = data.submission_locale;
  find("#original-language").hidden = !original || original === locale;
  for (const selector of [".message", "#telegram", "#reply"]) find(selector).lang = original || locale;
  find(".message").textContent = data.prompt || find(".message").dataset.prompt;
  if (data.card) find("#telegram").textContent = data.card;
  for (const phase of ["before", "after"]) {
    const outcome = data[phase];
    if (!outcome) continue;
    const field = find(`#${phase} strong`);
    const failedTests = outcome.failures > 0 || outcome.exit_code !== 0;
    const label = failedTests ? field.dataset.failing : field.dataset.passed;
    field.textContent = `${failedTests ? outcome.failures : outcome.count} / ${outcome.count} ${label}`;
    field.parentNode.dataset.outcome = failedTests ? "failed" : "passed";
  }
  find("#blank").hidden = Boolean(data.before) || failed;
  find("#changes").hidden = !data.diff;
  if (data.diff && !find("#patch").children.length) {
    for (const line of data.diff.trimEnd().split("\n")) {
      const span = document.createElement("span");
      span.className = line.startsWith("+++") || line.startsWith("---") || line.startsWith("@@") ? "context"
        : line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : "";
      span.textContent = line;
      find("#patch").append(span);
    }
  }
  find("#logs").hidden = !data.before;
  find("#log").textContent = [data.before, data.after].filter(Boolean).map((r) => r.log).join("\n");
  find("#reply").textContent = data.reply;
  find("#reply").hidden = !data.reply;
  find(".download").hidden = !data.sha256;
  if (data.sha256) find("#digest").textContent = `SHA-256  ${data.sha256}`;
}
function offline() {
  if (!stopped) {
    find("#offline").hidden = false;
    run.disabled = true;
  }
}
async function refresh() {
  const turn = ++navigate;
  clearTimeout(polling);
  try {
    const state = await request("/api/status");
    if (turn !== navigate || stopped) return;
    find("#offline").hidden = true;
    paint(state);
    if ((!terminal.has(state.state) || !state.settled) && state.state !== "IDLE") polling = setTimeout(refresh, 240);
  } catch { if (turn === navigate) offline(); }
}
run.addEventListener("click", async () => {
  if (busy || stopped) return;
  busy = run.disabled = true;
  try {
    await request(`/api/run?lang=${encodeURIComponent(locale)}`, true);
    await refresh();
  } catch { offline(); } finally { busy = false; }
});
find("#retry").addEventListener("click", refresh);
stopButton.addEventListener("click", async () => {
  if (stopped || !window.confirm(stopButton.dataset.confirm)) return;
  stopButton.disabled = true;
  try {
    await request("/api/stop", true);
    stopped = true;
    clearTimeout(polling);
    find("#end").hidden = false;
    find("#workspace").hidden = find("#offline").hidden = find(".language").hidden = true;
  } catch { offline(); stopButton.disabled = false; }
});
refresh();
