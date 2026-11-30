(() => {
  "use strict";
  const { api, money, me } = window.PaperLab;
  const $ = (id) => document.getElementById(id);
  const showError = (m) => { $("err").textContent = m; $("err").hidden = !m; };
  const sessionId = new URLSearchParams(location.search).get("session") || "";

  function render(s) {
    $("summary").hidden = false;
    $("s-plan").textContent = s.plan_name;
    $("s-amount").textContent = `${money(s.amount, s.currency)} / month`;
    $("s-id").textContent = s.session_id;
    $("s-status").textContent = s.status;
    $("s-status").className = `status ${s.status}`;
    const pending = s.status === "pending";
    $("actions").hidden = !pending;
    $("btn-done").hidden = pending;
    if (s.status === "paid") { $("ok").textContent = "Payment received. Pro is now active."; $("ok").hidden = false; }
    if (s.status === "failed") showError("Payment failed. Nothing was charged; you're still on Free.");
  }

  async function complete(outcome) {
    showError("");
    $("btn-pay").disabled = $("btn-fail").disabled = true;
    try {
      render(await api("/api/billing/mock/complete", { method: "POST", json: { session_id: sessionId, outcome } }));
    } catch (e) { showError(e.message); $("btn-pay").disabled = $("btn-fail").disabled = false; }
  }

  $("btn-pay").addEventListener("click", () => complete("success"));
  $("btn-fail").addEventListener("click", () => complete("failure"));

  (async () => {
    try {
      await me();
      if (!/^cs_[0-9a-f]{32}$/.test(sessionId)) return showError("Missing or invalid checkout session.");
      render(await api(`/api/billing/checkout/${encodeURIComponent(sessionId)}`));
    } catch (e) { showError(e.message); }
  })();
})();
