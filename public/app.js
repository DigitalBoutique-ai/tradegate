"use strict";
const $ = (id) => document.getElementById(id);
let sample = null;

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

async function loadSample() {
  const r = await fetch("/api/check?sample=1");
  sample = await r.json();
  $("req").value = JSON.stringify(sample, null, 2);
}

function render(data, httpStatus) {
  const out = $("out");
  if (data.error) {
    out.innerHTML = `<h2>Result</h2><p class="err">HTTP ${httpStatus}: ${esc(data.error)}</p>`;
    return;
  }
  const res = data.result;
  const rows = res.verdicts.map((v) => `
    <tr><td class="mono">${esc(v.order_id)}</td>
        <td><span class="pill ${esc(v.verdict)}">${esc(v.verdict)}</span></td>
        <td class="mono">${esc(v.rule_id ?? "")}</td>
        <td>${esc(v.message)}</td></tr>`).join("");
  const tickets = res.tickets.length ? `<table><tr><th>Ticket</th><th>Order</th><th>Fingerprint</th><th>Expires</th></tr>${
    res.tickets.map((t) => `<tr><td class="mono">${esc(t.ticket_id)}</td><td class="mono">${esc(t.order.id)}</td>
      <td class="mono">${esc(t.fingerprint.slice(0, 16))}…</td><td class="mono">${esc(t.expires_at)}</td></tr>`).join("")}</table>`
    : `<p class="empty">No tickets. ${res.pending_approval.length ? "PASS orders are waiting for interactive approval (add a mandate to authorize them)." : ""}</p>`;
  const placements = data.dry_run_placements.length
    ? `<table><tr><th>Ticket</th><th>Status</th></tr>${data.dry_run_placements.map((p) =>
        `<tr><td class="mono">${esc(p.ticket_id)}</td><td class="mono">${esc(p.status ?? p.refused)}</td></tr>`).join("")}</table>`
    : `<p class="empty">Nothing placed.</p>`;
  const refusals = Object.entries(res.refusals || {});
  out.innerHTML = `
    <h2>Result</h2>
    <div class="summary">
      <span>Outcome <b>${esc(data.outcome)}</b></span>
      <span>CLI exit code <b>${esc(data.cli_exit_code)}</b></span>
      <span>Audit chain <b>${data.audit.ok ? "verified" : "BROKEN"}</b> (${esc(data.audit.records)} records)</span>
    </div>
    <section><h2>Verdicts</h2><table><tr><th>Order</th><th>Verdict</th><th>Rule</th><th>Message</th></tr>${rows}</table></section>
    ${refusals.length ? `<section><h2>Refusals</h2><table>${refusals.map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td>${esc(v)}</td></tr>`).join("")}</table></section>` : ""}
    <section><h2>Tickets</h2>${tickets}</section>
    <section><h2>Dry-run placements</h2>${placements}</section>
    <details><summary>Raw response</summary><pre>${esc(JSON.stringify(data, null, 2))}</pre></details>`;
}

async function run() {
  let body;
  try { JSON.parse($("req").value); body = $("req").value; }  // send the text as typed: the server parses numbers strictly
  catch (e) { render({error: "request is not valid JSON: " + e.message}, "—"); return; }
  $("run").disabled = true; $("status").textContent = "Running…";
  try {
    const r = await fetch("/api/check", {method: "POST", headers: {"Content-Type": "application/json"}, body});
    render(await r.json(), r.status);
    $("status").textContent = "";
  } catch (e) {
    $("status").textContent = "Request failed: " + e.message;
  } finally {
    $("run").disabled = false;
  }
}

$("run").addEventListener("click", run);
$("reset").addEventListener("click", () => { $("req").value = JSON.stringify(sample, null, 2); });
$("nomandate").addEventListener("click", () => {
  try { const j = JSON.parse($("req").value); delete j.mandate; $("req").value = JSON.stringify(j, null, 2); } catch {}
});
loadSample().then(run);
