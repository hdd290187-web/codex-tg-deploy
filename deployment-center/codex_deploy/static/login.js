(() => {
  "use strict";
  const prefix = document.documentElement.dataset.prefix || "/codex-deploy";
  const form = document.getElementById("login-form");
  const passwordInput = document.getElementById("password");
  const errorBox = document.getElementById("login-error");
  const submitButton = document.getElementById("login-submit") || form.querySelector("button");

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.textContent = "";
    const password = passwordInput.value;
    if (!password) {
      errorBox.textContent = "请输入访问密码";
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
      errorBox.textContent = exc.message || "登录失败，请稍后重试";
      submitButton.disabled = false;
      submitButton.textContent = originalLabel;
      passwordInput.select();
    }
  });
})();
