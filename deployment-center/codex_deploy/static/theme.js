// Apply the saved theme before CSS paints, including when storage is blocked.
(() => {
  let theme;
  try { theme = localStorage.getItem("codex-deploy.theme"); } catch (_) { /* Use the system setting. */ }
  document.documentElement.dataset.theme = ["light", "dark"].includes(theme) ? theme : "system";
})();
(() => {
  const system = matchMedia("(prefers-color-scheme: dark)");
  const apply = () => document.documentElement.toggleAttribute("data-system-dark", system.matches);
  apply();
  system.addEventListener("change", apply);
})();
