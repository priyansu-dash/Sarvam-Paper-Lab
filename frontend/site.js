/* Shared helpers for the secondary pages (pricing, checkout, admin).
   No inline scripts anywhere: the CSP only allows same-origin script files. */
(() => {
  "use strict";

  class ApiError extends Error {
    constructor(code, message, status) { super(message); this.code = code; this.status = status; }
  }

  async function api(path, { method = "GET", json } = {}) {
    const opts = { method, headers: {} };
    if (json !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(json); }
    let res;
    try { res = await fetch(path, opts); }
    catch { throw new ApiError("network", "Cannot reach the server.", 0); }
    if (res.status === 401) {
      location.replace("/login.html");
      throw new ApiError("not_authenticated", "Please log in.", 401);
    }
    if (!res.ok) {
      let code = "http_" + res.status, message = `Request failed (${res.status})`;
      try { const b = await res.json(); if (b.error) ({ code, message } = b.error); } catch { /* not json */ }
      throw new ApiError(code, message, res.status);
    }
    return res.json();
  }

  /** Build an element without innerHTML: el("td", {className: "x"}, "text", child) */
  function el(tag, props = {}, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    for (const c of children) if (c != null) node.append(c instanceof Node ? c : String(c));
    return node;
  }

  const money = (minor, currency = "INR") =>
    new Intl.NumberFormat("en-IN", { style: "currency", currency, maximumFractionDigits: 0 }).format(minor / 100);

  async function me() {
    const { user } = await api("/api/auth/me");
    const name = document.getElementById("user-name"), role = document.getElementById("user-role");
    if (name) name.textContent = user.username;
    if (role) { role.textContent = user.role; role.className = `role ${user.role}`; }
    const badge = document.getElementById("user-badge");
    if (badge) badge.hidden = false;
    return user;
  }

  document.addEventListener("click", async (e) => {
    if (e.target.closest("#btn-logout")) {
      try { await api("/api/auth/logout", { method: "POST" }); } catch { /* ignore */ }
      location.replace("/login.html");
    }
  });

  window.PaperLab = { api, el, money, me, ApiError };
})();
