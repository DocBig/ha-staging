// ha-staging – Weboberfläche. Kein Framework, keine Inline-Skripte (CSP).
"use strict";

const csrf = () => (document.querySelector('meta[name="csrf"]') || {}).content || "";

async function api(method, url, body) {
  const opts = { method, headers: { "Accept": "application/json" }, credentials: "same-origin" };
  if (method !== "GET") {
    opts.headers["Content-Type"] = "application/json";
    opts.headers["X-CSRF-Token"] = csrf();
    opts.body = JSON.stringify(body || {});
  }
  const r = await fetch(url, opts);
  if (r.status === 401) { location.href = "/login"; throw new Error("Nicht angemeldet"); }
  let data = {};
  try { data = await r.json(); } catch (e) { /* leer */ }
  if (!r.ok) throw new Error(data.error || data.detail || `HTTP ${r.status}`);
  return data;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

// ---------------------------------------------------------------- Konsole
let consoleBusy = false;

const Konsole = {
  open(title) {
    consoleBusy = true;
    document.getElementById("console-reload").hidden = true;
    const c = document.getElementById("console");
    document.getElementById("console-title").textContent = title;
    const st = document.getElementById("console-state");
    st.textContent = "läuft"; st.className = "st";
    document.getElementById("console-out").textContent = "";
    c.hidden = false;
  },
  line(text) {
    const out = document.getElementById("console-out");
    out.textContent += text + "\n";
    out.scrollTop = out.scrollHeight;
  },
  done(ok, msg) {
    const st = document.getElementById("console-state");
    st.textContent = ok ? "fertig" : "Fehler";
    st.className = "st " + (ok ? "ok" : "err");
    if (msg) this.line(msg);
    consoleBusy = false;
    document.getElementById("console-reload").hidden = false;
  },
};

function follow(jobId, title, reload = true) {
  Konsole.open(title);
  const es = new EventSource(`/api/jobs/${jobId}/stream`);
  es.onmessage = (ev) => Konsole.line(JSON.parse(ev.data));
  es.addEventListener("done", (ev) => {
    es.close();
    const job = JSON.parse(ev.data);
    Konsole.done(job.ok);
    if (reload && job.ok) {
      Konsole.line("Seite wird aktualisiert …");
      setTimeout(() => location.reload(), 1500);
    } else if (!job.ok) {
      Konsole.line("Fehler – Ausgabe bleibt offen. „Seite aktualisieren“, wenn du fertig bist.");
    }
  });
  es.onerror = () => {
    // Verbindung verloren: Status einmal abfragen statt endlos neu zu verbinden
    es.close();
    api("GET", `/api/jobs/${jobId}`).then((job) => {
      if (job.done) { Konsole.done(job.ok, job.error); if (reload && job.ok) setTimeout(() => location.reload(), 2500); }
      else setTimeout(() => follow(jobId, title, reload), 2000);
    }).catch((e) => Konsole.done(false, e.message));
  };
}

async function startJob(url, body, title, reload = true) {
  try {
    const { job } = await api("POST", url, body);
    follow(job, title, reload);
  } catch (e) {
    Konsole.open(title);
    Konsole.done(false, "FEHLER: " + e.message);
  }
}

// ---------------------------------------------------------------- Diff-Ausgabe
function renderDiff(box, lines, title) {
  if (title) box.appendChild(el("div", "title", title));
  for (const l of lines) {
    let cls = "";
    if (l.startsWith("+++") || l.startsWith("---") || l.startsWith("@@")) cls = "h";
    else if (l.startsWith("+")) cls = "add";
    else if (l.startsWith("-")) cls = "del";
    box.appendChild(el("div", cls, l));
  }
}

async function showDiff(project, file) {
  const box = document.getElementById("diff");
  box.hidden = false; box.textContent = "";
  box.appendChild(el("div", "h", `Lade Diff für ${file} …`));
  try {
    const d = await api("GET", `/api/projects/${encodeURIComponent(project)}/diff?file=${encodeURIComponent(file)}`);
    box.textContent = "";
    renderDiff(box, d.lines, `${file}: HA → Staging`);
    box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  } catch (e) { box.textContent = "Fehler: " + e.message; }
}

async function showBackupDiff(project, backup) {
  const box = document.getElementById("backupdiff");
  box.hidden = false; box.textContent = "";
  box.appendChild(el("div", "h", `Vergleiche Backup ${backup} mit Staging …`));
  try {
    const d = await api("GET", `/api/projects/${encodeURIComponent(project)}/backupdiff?backup=${encodeURIComponent(backup)}`);
    box.textContent = "";
    box.appendChild(el("div", "title", `Backup ${d.backup} → aktueller Staging-Stand: ${d.total} Datei(en) unterschiedlich`));
    if (!d.files.length) box.appendChild(el("div", "h", "Identisch."));
    for (const f of d.files) {
      if (f.kind === "geändert") renderDiff(box, f.lines, `${f.file} (geändert)`);
      else box.appendChild(el("div", f.kind === "neu" ? "add" : "del", `${f.kind === "neu" ? "+" : "-"} ${f.file} (${f.kind})`));
    }
    box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  } catch (e) { box.textContent = "Fehler: " + e.message; }
}

// ---------------------------------------------------------------- HA-Log
async function loadLog() {
  const panel = document.getElementById("log-panel");
  if (!panel) return;
  const body = document.getElementById("log-body");
  const sum = document.getElementById("log-sum");
  body.textContent = "";
  body.appendChild(el("div", "empty", "Wird geladen …"));
  try {
    const d = await api("GET", `/api/projects/${encodeURIComponent(panel.dataset.project)}/log?lines=40`);
    body.textContent = "";
    const entries = d.entries.slice().reverse().slice(0, 12);
    const notes = { "has not been tested": "erwartet bei Custom-Integrationen" };
    let warn = 0, err = 0;
    for (const e of d.entries) { if (e.level === "WARNING") warn++; if (e.level === "ERROR" || e.level === "CRITICAL") err++; }
    if (!entries.length || (entries.length === 1 && !entries[0].level && entries[0].text.startsWith("Keine Log"))) {
      body.appendChild(el("div", "empty", `Keine Einträge zu „${d.filter}“.`));
    } else {
      for (const e of entries) {
        const row = el("div", "log-entry");
        const meta = el("div", "meta");
        if (e.level) meta.appendChild(el("span", "lvl " + e.level, e.level));
        meta.appendChild(el("span", "", [e.ts.split(" ")[1] || e.ts, e.source].filter(Boolean).join(" · ")));
        row.appendChild(meta);
        row.appendChild(el("div", "txt", e.text));
        for (const k in notes) if (e.text.includes(k)) row.appendChild(el("div", "meta", notes[k]));
        body.appendChild(row);
      }
    }
    sum.textContent = err ? `${err} Fehler, ${warn} Warnungen` : (warn ? `Keine Fehler, ${warn} Warnung${warn === 1 ? "" : "en"}` : "Keine Fehler oder Warnungen");
  } catch (e) {
    body.textContent = "";
    body.appendChild(el("div", "empty res-err", "Log nicht abrufbar: " + e.message));
    sum.textContent = "";
  }
}

// ---------------------------------------------------------------- Neustart-Banner
function restartBanner() {
  const b = document.querySelector(".banner[data-deadline]");
  if (!b) return;
  const span = b.querySelector(".countdown");
  const deadline = b.dataset.deadline ? parseFloat(b.dataset.deadline) * 1000 : null;
  let polling = false;

  const poll = async () => {
    try {
      const s = await api("GET", "/api/status");
      if (!s.pending.length && !s.restart_job) {
        if (!consoleBusy) location.reload();
        return;
      }
      const strong = b.querySelector("strong"), sub = b.querySelector(".banner-sub");
      if (s.restart_job && strong) {
        strong.textContent = "Neustart läuft …";
        if (sub) sub.textContent = "ha core check und Neustart von Home Assistant, dauert meist 1–2 Minuten.";
        b.querySelectorAll("[data-action=restart],[data-action=restart-discard]").forEach((x) => (x.hidden = true));
        let f = b.querySelector("[data-action=restart-follow]");
        if (!f) {
          f = el("button", "btn quiet", "Ausgabe anzeigen");
          f.type = "button"; f.dataset.action = "restart-follow";
          b.appendChild(f);
        }
        f.dataset.job = s.restart_job;
      }
    } catch (e) { /* HA-Neustart oder Netz kurz weg: weiter versuchen */ }
    setTimeout(poll, 4000);
  };

  if (b.dataset.restartJob) { polling = true; poll(); return; }
  if (!span || !deadline) return;
  const tick = () => {
    const left = Math.round((deadline - Date.now()) / 1000);
    if (left > 0) {
      span.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
      setTimeout(tick, 1000);
    } else {
      span.textContent = "jetzt";
      if (!polling) { polling = true; setTimeout(poll, 3000); }
    }
  };
  tick();
}

// ---------------------------------------------------------------- Aktionen
const actions = {
  async pull(btn) {
    const name = btn.dataset.project, force = btn.dataset.modified === "1";
    if (force && !confirm(`Im Staging von ${name} liegen Änderungen, die nicht aus Git stammen.\n\nMit dem Stand aus Git überschreiben?`)) return;
    await startJob(`/api/projects/${name}/pull`, { force }, `Git-Abruf ${name}`);
  },
  async dryrun(btn) { await startJob(`/api/projects/${btn.dataset.project}/dryrun`, {}, `Dry-Run ${btn.dataset.project}`); },
  async deploy(btn) {
    let restart = btn.dataset.restart === "1";
    if (btn.dataset.restartFlag) { const f = document.getElementById("restart-flag"); restart = !!(f && f.checked); }
    await startJob(`/api/projects/${btn.dataset.project}/deploy`, { restart }, `Deploy ${btn.dataset.project}`);
  },
  async rollback(btn) {
    const name = btn.dataset.project, b = btn.dataset.backup;
    if (!confirm(`${name} auf Backup ${b} zurücksetzen?\n\nDer aktuelle HA-Stand wird vorher gesichert.`)) return;
    await startJob(`/api/projects/${name}/rollback`, { backup: b, restart: true }, `Rollback ${name} → ${b}`);
  },
  async restart() {
    if (!confirm("Home Assistant jetzt prüfen und neu starten?")) return;
    await startJob("/api/restart", {}, "Neustart");
  },
  "restart-follow"(btn) { follow(btn.dataset.job, "Neustart"); },
  reload() { location.reload(); },
  async "restart-discard"() {
    try { await api("POST", "/api/restart/discard"); location.reload(); } catch (e) { alert(e.message); }
  },
  async check() { await startJob("/api/check", {}, "Verbindung prüfen", false); },
  diff(btn) { showDiff(btn.dataset.project, btn.dataset.file); },
  backupdiff(btn) { showBackupDiff(btn.dataset.project, btn.dataset.backup); },
  "reload-log"() { loadLog(); },
  "console-close"() { document.getElementById("console").hidden = true; },
  async logout() {
    try { await api("POST", "/api/logout"); } finally { location.href = "/login"; }
  },
};

document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (btn && actions[btn.dataset.action] && !btn.disabled) {
    ev.preventDefault();
    actions[btn.dataset.action](btn);
    return;
  }
  const f = ev.target.closest("[data-filter]");
  if (f) {
    document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("on", b === f));
    document.querySelectorAll(".card[data-type]").forEach((c) => {
      c.hidden = f.dataset.filter !== "all" && c.dataset.type !== f.dataset.filter;
    });
  }
});

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") document.getElementById("console")?.setAttribute("hidden", "");
});

// ---------------------------------------------------------------- Login
function initLogin() {
  const form = document.getElementById("login-form");
  if (!form) return;
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const err = document.getElementById("login-error");
    err.textContent = "";
    try {
      const r = await fetch("/api/login", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: document.getElementById("password").value }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) { err.textContent = d.error || `Anmeldung fehlgeschlagen (${r.status})`; return; }
      location.href = "/";
    } catch (e) { err.textContent = e.message; }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initLogin();
  restartBanner();
  loadLog();
});
