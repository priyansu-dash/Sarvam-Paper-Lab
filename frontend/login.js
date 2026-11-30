/* Login / register page. The session lives in an httpOnly cookie set by the
   server — this script never sees or stores a token. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const USERNAME_RE = /^[A-Za-z0-9_]{3,32}$/;
  let mode = "login";

  // Already signed in? Go straight to the app.
  fetch("/api/auth/me").then((r) => { if (r.ok) location.replace("/"); }).catch(() => {});

  function setMode(next) {
    mode = next;
    const isLogin = mode === "login";
    $("tab-login").classList.toggle("active", isLogin);
    $("tab-register").classList.toggle("active", !isLogin);
    $("tab-login").setAttribute("aria-selected", String(isLogin));
    $("tab-register").setAttribute("aria-selected", String(!isLogin));
    $("auth-title").textContent = isLogin ? "Sign in" : "Create account";
    $("auth-submit").querySelector(".btn-label").textContent = isLogin ? "Sign in" : "Create account";
    $("password").autocomplete = isLogin ? "current-password" : "new-password";
    $("username-hint").hidden = isLogin;
    $("password-hint").hidden = isLogin;
    showError("");
  }
  $("tab-login").addEventListener("click", () => setMode("login"));
  $("tab-register").addEventListener("click", () => setMode("register"));
  setMode("login");

  function showError(msg) {
    $("auth-error").textContent = msg;
    $("auth-error").hidden = !msg;
  }

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const username = $("username").value.trim();
    const password = $("password").value;

    // Client-side checks are only for quick feedback; the server re-validates everything.
    if (mode === "register") {
      if (!USERNAME_RE.test(username)) return showError("Username must be 3–32 letters, digits or underscores.");
      if (password.length < 10 || password.length > 128) return showError("Password must be 10–128 characters.");
    } else if (!username || !password) {
      return showError("Enter your username and password.");
    }

    const btn = $("auth-submit");
    btn.disabled = true;
    btn.classList.add("loading");
    try {
      const res = await fetch(`/api/auth/${mode}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (res.ok) { location.replace("/"); return; }
      let msg = `Request failed (${res.status})`;
      try { const b = await res.json(); if (b.error && b.error.message) msg = b.error.message; } catch { /* not json */ }
      showError(msg);
    } catch {
      showError("Cannot reach the server. Is it running?");
    } finally {
      btn.disabled = false;
      btn.classList.remove("loading");
    }
  });
})();
