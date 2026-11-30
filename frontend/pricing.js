(() => {
  "use strict";
  const { api, el, money, me } = window.PaperLab;
  const $ = (id) => document.getElementById(id);
  const FEATURE_LABELS = {
    upload: "Upload + OCR papers", summarize: "Summaries", ask: "Grounded Q&A",
    tts: "Read-aloud (TTS)", transcribe: "Voice questions (STT)",
  };
  const showError = (m) => { $("err").textContent = m; $("err").hidden = !m; };

  async function startCheckout(btn) {
    btn.disabled = true;
    try {
      const s = await api("/api/billing/checkout", { method: "POST", json: { plan: "paid" } });
      location.assign(s.checkout_url);
    } catch (e) { showError(e.message); btn.disabled = false; }
  }

  function card(plan, role, costs) {
    const isCurrent = plan.role === role;
    const features = el("ul", { className: "feat" });
    for (const [f, label] of Object.entries(FEATURE_LABELS)) {
      const has = plan.features.includes(f);
      features.append(el("li", { className: has ? "yes" : "no" }, has ? "✓ " : "✕ ", label,
        has ? el("span", { className: "dim" }, ` · ${costs[f]} cr`) : null));
    }
    const credits = plan.daily_credits === null ? "Unlimited credits" : `${plan.daily_credits} credits / day`;
    const pages = plan.max_pages === null ? "No page cap" : `Up to ${plan.max_pages} pages per paper`;
    let action;
    if (isCurrent) action = el("span", { className: "chip ok" }, "current plan");
    else if (plan.role === "paid" && role === "free") {
      action = el("button", { type: "button", className: "btn primary" }, "Upgrade to Pro");
      action.addEventListener("click", () => startCheckout(action));
    }
    return el("article", { className: `plan-card${plan.role === "paid" ? " featured" : ""}` },
      el("h2", { className: "card-title" }, plan.name),
      el("p", { className: "price" }, plan.price ? money(plan.price, plan.currency) : "₹0",
        el("span", { className: "dim small" }, " / month")),
      el("p", { className: "small" }, credits), el("p", { className: "small dim" }, pages),
      features, action);
  }

  async function load() {
    try {
      const [user, catalog] = await Promise.all([me(), api("/api/plans")]);
      const box = $("plans");
      box.replaceChildren(...catalog.plans.filter((p) => p.role !== "admin")
        .map((p) => card(p, user.role, catalog.costs)));
      $("current").hidden = false;
      const name = { free: "Free", paid: "Pro", admin: "Admin (unlimited)" }[user.role];
      $("current-text").textContent = `You're on the ${name} plan.`;
      $("btn-cancel").hidden = user.role !== "paid";
    } catch (e) { showError(e.message); }
  }

  $("btn-cancel").addEventListener("click", async () => {
    if (!confirm("Downgrade to Free? Read-aloud and voice questions will be locked.")) return;
    try { await api("/api/billing/cancel", { method: "POST" }); load(); }
    catch (e) { showError(e.message); }
  });
  load();
})();
