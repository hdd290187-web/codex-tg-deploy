(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const form = document.getElementById("login-form");
  const passwordInput = document.getElementById("password");
  const toggleBtn = document.getElementById("toggle-password");
  const errorBox = document.getElementById("login-error");
  const submitButton = document.getElementById("login-submit");

  function setError(message) {
    const text = String(message || "").trim();
    errorBox.textContent = text;
    errorBox.classList.toggle("hidden", !text);
    passwordInput.classList.toggle("is-invalid", Boolean(text));
  }

  if (toggleBtn && passwordInput) {
    toggleBtn.addEventListener("click", () => {
      const showing = passwordInput.type === "text";
      passwordInput.type = showing ? "password" : "text";
      toggleBtn.classList.toggle("is-visible", !showing);
      toggleBtn.setAttribute("aria-pressed", showing ? "false" : "true");
      toggleBtn.setAttribute("aria-label", showing ? "显示密码" : "隐藏密码");
      passwordInput.focus();
    });
  }

  passwordInput.addEventListener("input", () => {
    if (!errorBox.classList.contains("hidden")) {
      setError("");
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    setError("");
    const password = passwordInput.value;
    if (!password) {
      setError("请输入管理员访问密码");
      passwordInput.focus();
      return;
    }

    const originalLabel = submitButton.textContent;
    submitButton.disabled = true;
    submitButton.textContent = "验证中…";
    try {
      const response = await fetch(`${prefix}/api/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = Array.isArray(data.detail)
          ? data.detail.map((item) => item.msg).join("；")
          : data.detail;
        throw new Error(detail || `登录失败 (${response.status})`);
      }
      location.reload();
    } catch (exc) {
      setError(exc.message || "登录失败，请稍后重试");
      submitButton.disabled = false;
      submitButton.textContent = originalLabel;
      passwordInput.select();
    }
  });
})();
