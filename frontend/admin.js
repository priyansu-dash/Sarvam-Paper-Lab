(() => {
  "use strict";
  const { api, el, money, me } = window.PaperLab;
  const $ = (id) => document.getElementById(id);
  const showError = (m) => { $("err").textContent = m; $("err").hidden = !m; };
  const when = (iso) => new Date(iso).toLocaleString();
  let usageFilter = null;

  function stat(label, value) {
    return el("div", { className: "stat" }, el("span", { className: "dim small" }, label),
      el("strong", { className: "mono" }, value));
  }

  async function loadStats() {
    const s = await api("/api/admin/stats");
    $("stats").replaceChildren(
      stat("free users", s.users.free), stat("pro users", s.users.paid), stat("admins", s.users.admin),
      stat("credits spent today", s.credits_spent_today), stat("payments", s.payments.paid),
      stat("revenue (mock)", money(s.payments.revenue, s.payments.currency)));
  }

  async function act(fn) {
    showError("");
    try { await fn(); await Promise.all([loadUsers(), loadStats(), loadUsage()]); }
    catch (e) { showError(e.message); }
  }

  function userRow(u) {
    const credits = u.credits_limit === null ? `${u.credits_used} / ∞` : `${u.credits_used} / ${u.credits_limit}`;
    const actions = el("td", { className: "actions" });
    if (u.role !== "admin") {
      const toggle = el("button", { type: "button", className: "btn small ghost" },
        u.role === "paid" ? "Set Free" : "Set Pro");
      toggle.addEventListener("click", () => act(() =>
        api(`/api/admin/users/${u.id}`, { method: "PATCH", json: { role: u.role === "paid" ? "free" : "paid" } })));
      const reset = el("button", { type: "button", className: "btn small ghost" }, "Reset credits");
      reset.addEventListener("click", () => act(() =>
        api(`/api/admin/users/${u.id}/reset-credits`, { method: "POST" })));
      actions.append(toggle, reset);
    }
    const usage = el("button", { type: "button", className: "btn small ghost" }, "Usage");
    usage.addEventListener("click", () => { usageFilter = u; loadUsage().catch((e) => showError(e.message)); });
    actions.append(usage);
    return el("tr", {}, el("td", { className: "mono" }, u.id), el("td", {}, u.username),
      el("td", {}, el("span", { className: `role-pill ${u.role}` }, u.plan)),
      el("td", { className: "mono" }, credits), el("td", { className: "mono" }, u.chats),
      el("td", { className: "small dim" }, when(u.created_at)), actions);
  }

  async function loadUsers() {
    const q = $("q").value.trim();
    const { users } = await api(`/api/admin/users${q ? `?q=${encodeURIComponent(q)}` : ""}`);
    $("users").replaceChildren(...(users.length ? users.map(userRow)
      : [el("tr", {}, el("td", { colSpan: 7, className: "dim" }, "No users match."))]));
  }

  async function loadUsage() {
    const qs = usageFilter ? `?user_id=${usageFilter.id}` : "";
    const { events } = await api(`/api/admin/usage${qs}`);
    $("btn-all-usage").hidden = !usageFilter;
    $("usage").replaceChildren(...(events.length ? events.map((e) => el("tr", {},
      el("td", { className: "small dim" }, when(e.at)), el("td", {}, e.username),
      el("td", { className: "mono" }, e.feature),
      el("td", { className: `mono ${e.cost < 0 ? "refund" : ""}` }, e.cost)))
      : [el("tr", {}, el("td", { colSpan: 4, className: "dim" }, "No usage yet."))]));
  }

  async function loadPayments() {
    const { payments } = await api("/api/admin/payments");
    $("payments").replaceChildren(...(payments.length ? payments.map((p) => el("tr", {},
      el("td", { className: "small dim" }, when(p.at)), el("td", {}, p.username), el("td", {}, p.plan),
      el("td", { className: "mono" }, money(p.amount, p.currency)),
      el("td", {}, el("span", { className: `status ${p.status}` }, p.status)),
      el("td", { className: "mono small dim" }, p.id)))
      : [el("tr", {}, el("td", { colSpan: 6, className: "dim" }, "No payments yet."))]));
  }

  $("btn-all-usage").addEventListener("click", () => { usageFilter = null; loadUsage().catch((e) => showError(e.message)); });
  let t;
  $("q").addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => loadUsers().catch((e) => showError(e.message)), 250); });

  (async () => {
    try {
      const user = await me();
      if (user.role !== "admin") { location.replace("/"); return; }
      await Promise.all([loadStats(), loadUsers(), loadUsage(), loadPayments()]);
    } catch (e) { showError(e.message); }
  })();
})();
