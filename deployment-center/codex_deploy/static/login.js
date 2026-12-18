(() => {
  "use strict";
  const { api, byId, maskSecret, showError, t } = window.center;
  const input = byId("password");
  const submit = byId("login-submit");
  function setError(text) {
    showError(byId("login-error"), text);
    input.setAttribute("aria-invalid", String(Boolean(text)));
  }
  input.addEventListener("input", () => setError(""));
  byId("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    if (!input.value) {
      setError(t("login.missing"));
      input.focus();
      return;
    }
    setError("");
    maskSecret(input);
    submit.disabled = true;
    submit.textContent = t("login.busy");
    try {
      await api("/api/login", { method: "POST", body: JSON.stringify({ password: input.value }) });
      input.value = "";
      location.reload();
    } catch (error) {
      setError(error.message);
      submit.disabled = false;
      submit.textContent = t("login.submit");
      input.select();
    }
  });
})();
