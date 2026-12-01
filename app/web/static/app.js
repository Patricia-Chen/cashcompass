/* CashCompass front end.
 *
 * Vanilla JS plus htmx. There is no build step and no framework: the pages are
 * server-rendered, and this file only handles the four things a server-rendered
 * page cannot do on its own -- streaming the agent turn, rendering a write
 * confirmation card, drawing the projection chart and posting an undo.
 *
 * The agent turn is consumed with fetch + ReadableStream rather than EventSource
 * because EventSource cannot POST, and the turn needs a CSRF token in the body.
 */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const csrf = () =>
    (document.querySelector('meta[name="csrf-token"]') || {}).content ||
    (window.CC_CHAT && window.CC_CHAT.csrfToken) || "";

  /* ── small utilities ───────────────────────────────────────────────── */
  let toastTimer = null;
  function toast(message) {
    const el = $("#toast");
    if (!el) return;
    $("#toastMsg", el).textContent = message;
    el.classList.add("on");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("on"), 3600);
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  /* Renders the agent's plain-text answer. The model is instructed to write
   * prose and tight bullet lists, so this handles paragraphs, "- " bullets and
   * nothing else -- deliberately not a markdown engine, because anything richer
   * would be a place for injected markup to hide. */
  function renderAnswer(text) {
    const blocks = String(text || "").split(/\n{2,}/);
    return blocks.map((block) => {
      const lines = block.split("\n").map((l) => l.trim()).filter(Boolean);
      if (!lines.length) return "";
      if (lines.every((l) => /^[-*]\s+/.test(l))) {
        return "<ul>" + lines.map((l) => "<li>" + escapeHtml(l.replace(/^[-*]\s+/, "")) + "</li>").join("") + "</ul>";
      }
      return "<p>" + escapeHtml(lines.join(" ")).replace(/_([^_]+)_/g, "<em>$1</em>") + "</p>";
    }).join("");
  }

  /* ── quick capture ([D11]) ─────────────────────────────────────────── */
  function focusCapture() {
    const input = $("#qcInput");
    if (!input) return;
    input.focus();
    input.scrollIntoView({ block: "end", behavior: "smooth" });
  }

  async function quickCapture() {
    const input = $("#qcInput");
    const text = (input.value || "").trim();
    if (!text) { focusCapture(); return; }
    input.value = "";
    const body = new FormData();
    body.append("text", text);
    body.append("csrf_token", csrf());
    toast("Reading that sentence…");
    let result;
    try {
      const response = await fetch("/capture/quick", { method: "POST", body });
      result = await response.json();
    } catch (err) {
      toast("Quick capture failed: " + err.message);
      return;
    }
    if (result.ok && result.confirm_token) {
      showConfirmCard(result.confirm_token, "record_transaction", result.diff, {
        onDone: () => toast("Saved to your ledger."),
      });
      return;
    }
    const missing = (result.needs_clarification || []).join(", ");
    toast(result.error || (missing ? "I still need: " + missing : "Could not read that."));
    input.value = text;
    focusCapture();
  }

  /* ── write confirmation (A8) ───────────────────────────────────────── */
  function diffRows(diff) {
    const fields = (diff && diff.fields) || {};
    return Object.keys(fields).map(
      (key) => "<div>" + escapeHtml(humanise(key)) + "</div><div>" + escapeHtml(fields[key]) + "</div>"
    ).join("");
  }

  function humanise(key) {
    return key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function showConfirmCard(token, tool, diff, opts) {
    const root = $("#confirmRoot") || document.body;
    const card = document.createElement("div");
    card.className = "modal";
    const warnings = ((diff && diff.warnings) || [])
      .map((w) => '<div class="alert warn" style="margin:0 0 8px">' + escapeHtml(w) + "</div>")
      .join("");
    card.innerHTML =
      '<div class="modal-c" style="padding:20px">' +
        '<div class="between" style="margin-bottom:12px">' +
          "<h3 style=\"font-size:15px\">Confirm before this is written</h3>" +
          '<span class="pill info"><span class="dot"></span>' + escapeHtml(tool.replace(/_/g, " ")) + "</span>" +
        "</div>" +
        '<div class="confirm" style="margin:0 0 12px">' +
          "<div class=\"kv\">" + diffRows(diff) + "</div>" +
          '<div class="src">Single-use token <code>' + escapeHtml(token.slice(0, 12)) + "…</code>. " +
          "The write executes from what the server stored when it issued this token, so it " +
          "cannot be altered between this card and the commit.</div>" +
        "</div>" + warnings +
        '<div class="row" style="justify-content:flex-end;gap:8px">' +
          '<button class="btn ghost" type="button" data-act="cancel">Cancel</button>' +
          '<button class="btn primary" type="button" data-act="confirm">Confirm and write</button>' +
        "</div>" +
      "</div>";
    root.appendChild(card);

    card.addEventListener("click", async (event) => {
      const action = event.target.getAttribute && event.target.getAttribute("data-act");
      if (!action) return;
      const url = action === "confirm" ? "/chat/confirm" : "/chat/confirm/cancel";
      card.remove();
      try {
        const response = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          body: JSON.stringify({ confirm_token: token }),
        });
        const payload = await response.json();
        if (action === "cancel") { toast("Cancelled. Nothing was written."); return; }
        if (payload.ok) {
          toast((opts && opts.onDone && opts.onDone()) || "Written to your ledger.");
          if (payload.undoable && payload.undoable.length) renderUndoTray(payload.undoable);
        } else {
          toast(payload.error || "The confirmation was rejected.");
        }
      } catch (err) {
        toast("Confirmation failed: " + err.message);
      }
    });
  }

  function renderUndoTray(items) {
    const tray = $("#undoTray");
    if (!tray) return;
    tray.innerHTML = "";
    (items || []).slice(0, 3).forEach((item) => {
      const el = document.createElement("div");
      el.className = "tray-item";
      el.innerHTML =
        '<div class="row"><span class="grow">' + escapeHtml(item.action + " " + (item.label || item.entity_type)) +
        '</span><button class="btn sm" type="button" data-undo="' + item.audit_id + '">Undo</button></div>';
      tray.appendChild(el);
      setTimeout(() => el.remove(), 24000);
    });
  }

  async function undo(auditId, button) {
    if (button) button.disabled = true;
    try {
      const response = await fetch("/undo/" + auditId, {
        method: "POST",
        headers: { "X-CSRF-Token": csrf() },
      });
      const payload = await response.json();
      toast(payload.ok ? "Undone. The inverse is recorded in the audit log." : (payload.error || "Could not undo."));
      if (payload.ok && payload.undoable !== undefined) renderUndoTray(payload.undoable);
      if (payload.ok) setTimeout(() => window.location.reload(), 900);
      else if (button) button.disabled = false;
    } catch (err) {
      toast("Undo failed: " + err.message);
      if (button) button.disabled = false;
    }
  }

  /* ── streaming a turn ──────────────────────────────────────────────── */
  function appendMessage(role, html) {
    const chat = $("#chat");
    if (!chat) return null;
    const wrap = document.createElement("div");
    wrap.className = "msg " + (role === "user" ? "user" : "bot");
    wrap.innerHTML =
      '<div class="av">' + (role === "user" ? escapeHtml(window.CC_INITIALS || "ME") : "CC") + "</div>" +
      '<div class="bubble"><div class="body">' + html + "</div></div>";
    chat.appendChild(wrap);
    chat.scrollIntoView({ block: "end", behavior: "smooth" });
    return wrap;
  }

  function toolLine(panel, data) {
    const el = document.createElement("div");
    el.className = "tool " + (data.status || "");
    el.innerHTML =
      "<span>" + escapeHtml(data.name) + "</span>" +
      "<span class=\"faint\">" + escapeHtml(data.summary || "") + "</span>" +
      '<span class="st">' + escapeHtml(data.status || "") + "</span>";
    if (data.duplicate) el.title = "Duplicate call: the earlier result was reused.";
    panel.appendChild(el);
    return el;
  }

  function setMeta(id, value) {
    const el = $(id);
    if (el) el.textContent = value;
  }

  async function sendTurn(text) {
    const chat = $("#chat");
    const panel = $("#toolPanel");
    if (!chat) return;
    if (panel) panel.innerHTML = "";
    appendMessage("user", "<p>" + escapeHtml(text) + "</p>");

    const bubble = appendMessage("assistant", '<div class="body"><span class="stream-caret"></span></div>');
    const bodyEl = $(".body", bubble);
    let buffer = "";
    let pendingConfirm = null;

    const form = new FormData();
    form.append("text", text);
    form.append("csrf_token", csrf());
    if (window.CC_CHAT && window.CC_CHAT.sessionId) {
      form.append("session_id", String(window.CC_CHAT.sessionId));
    }

    let response;
    try {
      response = await fetch("/chat/messages", { method: "POST", body: form });
    } catch (err) {
      bodyEl.innerHTML = "<p>Could not reach the server: " + escapeHtml(err.message) + "</p>";
      return;
    }
    if (!response.ok || !response.body) {
      bodyEl.innerHTML = "<p>The request was rejected (" + response.status + ").</p>";
      return;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let raw = "";
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      raw += decoder.decode(chunk.value, { stream: true });
      let boundary;
      while ((boundary = raw.indexOf("\n\n")) >= 0) {
        const frame = raw.slice(0, boundary);
        raw = raw.slice(boundary + 2);
        const event = parseFrame(frame);
        if (event) handle(event, { bodyEl, panel, bufferRef: (v) => { buffer = v; },
                                  setBuffer: () => buffer, pending: (v) => { pendingConfirm = v; } });
      }
    }
    if (pendingConfirm) {
      showConfirmCard(pendingConfirm.confirm_token, pendingConfirm.tool, pendingConfirm.diff);
    }
  }

  function parseFrame(frame) {
    let name = "message";
    const dataLines = [];
    frame.split("\n").forEach((line) => {
      if (line.startsWith("event:")) name = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    });
    if (!dataLines.length) return null;
    let data;
    try { data = JSON.parse(dataLines.join("\n")); } catch (err) { data = { raw: dataLines.join("\n") }; }
    return { name, data };
  }

  let streamed = "";
  function handle(event, ctx) {
    const { name, data } = event;
    switch (name) {
      case "start":
        setMeta("#metaPrompt", data.prompt_version);
        break;
      case "status":
        setMeta("#metaModel", data.model_available ? data.model : "rule-based (degraded)");
        break;
      case "session":
        if (window.CC_CHAT) window.CC_CHAT.sessionId = data.session_id;
        break;
      case "model":
        setMeta("#metaIters", String(data.iteration));
        break;
      case "tool":
        if (ctx.panel) toolLine(ctx.panel, data);
        break;
      case "degraded":
        if (ctx.panel) toolLine(ctx.panel, { name: "degraded", status: "ambiguous", summary: data.reason });
        break;
      case "verifier":
        setMeta("#metaVerifier", data.ok ? "pass" : (data.action || "fail") + " (" + (data.unmatched || []).length + ")");
        break;
      case "confirm":
        ctx.pending(data);
        break;
      case "delta":
        streamed += data.text || "";
        ctx.bodyEl.innerHTML = renderAnswer(streamed);
        break;
      case "memory":
        if (data.status === "needs_confirmation") toast(data.question || "Should I remember that?");
        break;
      case "done": {
        streamed = "";
        setMeta("#metaIters", String(data.iterations));
        setMeta("#metaTokens", (data.input_tokens || 0) + " in / " + (data.output_tokens || 0) + " out");
        setMeta("#metaLatency", data.latency_ms + " ms" + (data.first_token_ms ? " (first " + data.first_token_ms + " ms)" : ""));
        const v = data.verifier || {};
        setMeta("#metaVerifier", v.ok ? "pass (" + (v.claims || 0) + " figures)" : "reduced");
        if (v.unmatched && v.unmatched.length) {
          const note = document.createElement("div");
          note.className = "verifier-note";
          note.textContent = "Figure verifier removed " + v.unmatched.length +
            " untraceable amount(s): " + v.unmatched.map((u) => u.raw).join(", ") + ".";
          ctx.bodyEl.appendChild(note);
        }
        if (data.degraded) {
          const note = document.createElement("div");
          note.className = "degraded-note";
          note.textContent = "Reduced mode: the language model was unavailable, so this answer was produced by rule-based parsing and the same deterministic engines.";
          ctx.bodyEl.appendChild(note);
        }
        addFeedback(ctx.bodyEl, data.message_id);
        break;
      }
      case "warning":
        toast(data.message || "Warning");
        break;
      case "error":
        ctx.bodyEl.innerHTML = '<div class="alert err" style="margin:0">' + escapeHtml(data.message || data.code || "error") + "</div>";
        break;
      default:
        break;
    }
  }

  function addFeedback(host, messageId) {
    if (!messageId) return;
    const bar = document.createElement("div");
    bar.className = "fb";
    bar.innerHTML = '<button type="button" data-fb="1">Helpful</button>' +
                    '<button type="button" data-fb="-1">Wrong</button>';
    bar.addEventListener("click", async (event) => {
      const score = event.target.getAttribute && event.target.getAttribute("data-fb");
      if (!score) return;
      await fetch("/chat/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
        body: JSON.stringify({ message_id: messageId, score: Number(score) }),
      });
      bar.innerHTML = '<span class="faint">Thanks &mdash; recorded against this turn.</span>';
    });
    host.parentElement.appendChild(bar);
  }

  /* ── charts ────────────────────────────────────────────────────────── */
  function drawProjection(canvasId, spec) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || typeof Chart === "undefined" || !spec || !spec.labels || !spec.labels.length) return;
    const styles = getComputedStyle(document.documentElement);
    const primary = styles.getPropertyValue("--primary").trim() || "#1d4ed8";
    const negative = styles.getPropertyValue("--neg").trim() || "#b91c1c";
    const amber = "#f59e0b";
    const datasets = [{
      label: "Projected balance (HKD)",
      data: spec.balances.map(Number),
      borderColor: primary,
      backgroundColor: "rgba(29,78,216,.10)",
      fill: true, tension: .22, pointRadius: 0, borderWidth: 2,
    }];
    if (spec.buffer && spec.buffer.length) {
      datasets.push({
        label: "Safety buffer", data: spec.buffer.map(Number), borderColor: amber,
        borderDash: [5, 4], pointRadius: 0, borderWidth: 1.5, fill: false,
      });
    }
    if (spec.income) {
      datasets.push({
        label: "Income that day", data: spec.income.map(Number), borderColor: "#047857",
        pointRadius: 0, borderWidth: 1.2, fill: false, tension: 0,
      });
    }
    new Chart(canvas, {
      type: "line",
      data: { labels: spec.labels, datasets },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (item) => item.dataset.label + ": HKD " + Number(item.parsed.y).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
            },
          },
          annotation: undefined,
        },
        scales: {
          x: { ticks: { maxTicksLimit: 8, font: { size: 10 }, color: "#94a3b8" }, grid: { display: false } },
          y: { ticks: { font: { size: 10 }, color: "#94a3b8",
                        callback: (v) => Number(v).toLocaleString() },
               grid: { color: "#eef2f6" } },
        },
      },
      plugins: spec.shortfall ? [{
        id: "shortfallMarker",
        afterDatasetsDraw(chart) {
          const index = spec.labels.indexOf(spec.shortfall);
          if (index < 0) return;
          const x = chart.scales.x.getPixelForValue(index);
          const area = chart.chartArea;
          const ctx2 = chart.ctx;
          ctx2.save();
          ctx2.strokeStyle = negative; ctx2.lineWidth = 1.5; ctx2.setLineDash([4, 3]);
          ctx2.beginPath(); ctx2.moveTo(x, area.top); ctx2.lineTo(x, area.bottom); ctx2.stroke();
          ctx2.setLineDash([]); ctx2.fillStyle = negative; ctx2.font = "600 10px sans-serif";
          ctx2.fillText("shortfall " + spec.shortfall, x + 5, area.top + 12);
          ctx2.restore();
        },
      }] : [],
    });
  }

  function drawBars(canvasId, spec) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || typeof Chart === "undefined" || !spec || !spec.labels.length) return;
    new Chart(canvas, {
      type: "bar",
      data: {
        labels: spec.labels,
        datasets: [{ label: "Spending (HKD)", data: spec.values.map(Number),
                     backgroundColor: "rgba(29,78,216,.75)", borderRadius: 4 }],
      },
      options: {
        responsive: true, maintainAspectRatio: false, indexAxis: "y",
        plugins: { legend: { display: false },
                   tooltip: { callbacks: { label: (i) => "HKD " + Number(i.parsed.x).toFixed(2) } } },
        scales: { x: { ticks: { font: { size: 10 }, color: "#94a3b8" }, grid: { color: "#eef2f6" } },
                  y: { ticks: { font: { size: 11 }, color: "#64748b" }, grid: { display: false } } },
      },
    });
  }

  /* ── wiring ────────────────────────────────────────────────────────── */
  document.addEventListener("DOMContentLoaded", () => {
    const qc = $("#qcInput");
    if (qc) {
      qc.addEventListener("keydown", (event) => {
        if (event.key === "Enter") { event.preventDefault(); quickCapture(); }
      });
    }

    const composer = $("#composer");
    if (composer) {
      composer.addEventListener("submit", (event) => {
        event.preventDefault();
        const input = $("#composerInput");
        const text = (input.value || "").trim();
        if (!text) return;
        input.value = "";
        sendTurn(text);
      });
    }

    $$("[data-send]").forEach((chip) =>
      chip.addEventListener("click", () => sendTurn(chip.getAttribute("data-send")))
    );

    document.addEventListener("click", (event) => {
      const undoId = event.target.getAttribute && event.target.getAttribute("data-undo");
      if (undoId) { undo(undoId, event.target); return; }
      const fb = event.target.getAttribute && event.target.getAttribute("data-fb");
      const id = event.target.getAttribute && event.target.getAttribute("data-id");
      if (fb && id) {
        fetch("/chat/feedback", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          body: JSON.stringify({ message_id: Number(id), score: Number(fb) }),
        }).then(() => {
          const bar = event.target.parentElement;
          if (bar) bar.innerHTML = '<span class="faint">Thanks &mdash; recorded against this turn.</span>';
        });
      }
    });

    if (window.CC_PROJECTION) drawProjection("projChart", window.CC_PROJECTION);
    if (window.CC_FORECAST) drawProjection("forecastChart", window.CC_FORECAST);
    if (window.CC_CATEGORIES) drawBars("categoryChart", window.CC_CATEGORIES);
  });

  window.cc = { toast, focusCapture, quickCapture, sendTurn, undo, renderUndoTray, showConfirmCard };
})();