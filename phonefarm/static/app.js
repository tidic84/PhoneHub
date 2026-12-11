"use strict";
// Panneau Phone Farm.
// Chaque téléphone a son flux vidéo (WebCodecs H.264) affiché en miniature dans la liste.
// Un seul téléphone est « actif » : il est affiché en grand et c'est le seul qui reçoit
// la souris, le doigt et le clavier. Le mode « Reproduire mes gestes » rejoue en plus
// ces gestes sur les téléphones cochés.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const players = new Map();      // serial -> Player
let allowShell = false;
let focused = null;             // Player actif
const WS_BASE = (location.protocol === "https:" ? "wss://" : "ws://") + location.host;
const POINTER_GENERIC_FINGER = -2;
const THUMB_MAX_H = 360;        // hauteur max (px) dessinée dans une miniature
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { } },
};

// --- Notifications ------------------------------------------------------------------
function toast(text, kind = "") {
  if (!text) return;
  const el = document.createElement("div");
  el.className = "toast " + kind;
  const msg = document.createElement("div");
  msg.className = "msg"; msg.textContent = text;
  const close = document.createElement("button");
  close.className = "btn btn-ghost btn-icon btn-sm"; close.setAttribute("aria-label", "Fermer");
  close.innerHTML = '<svg class="icon"><use href="#i-x"/></svg>';
  close.onclick = () => el.remove();
  el.append(msg, close);
  $("#toasts").appendChild(el);
  while ($("#toasts").childElementCount > 4) $("#toasts").firstChild.remove();
  const ms = kind === "err" ? 12000 : Math.min(20000, 5000 + text.length * 30);
  let timer = setTimeout(() => el.remove(), ms);
  el.addEventListener("mouseenter", () => clearTimeout(timer));
  el.addEventListener("mouseleave", () => { timer = setTimeout(() => el.remove(), 4000); });
}
const toastErr = text => toast(text, "err");

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("non connecté"); }
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("json") ? await res.json() : await res.blob();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}
const postJSON = (path, body) => api(path, {
  method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
});

function checkedSerials() {
  return [...players.values()].filter(p => p.pick.checked).map(p => p.serial);
}
// Téléphones visés par une action, d'après un groupe de boutons « Ce téléphone / Cochés / Tous ».
function targetsFor(name) {
  const scope = $(`input[name="${name}"]:checked`).value;
  if (scope === "all") return "all";
  if (scope === "sel") {
    const s = checkedSerials();
    if (!s.length) throw new Error("Aucun téléphone coché. Cochez-en dans la liste, ou choisissez « Tous ».");
    return s;
  }
  if (!focused) throw new Error("Aucun téléphone actif.");
  return [focused.serial];
}
function summarize(results) {
  return Object.entries(results).map(([s, r]) => {
    const name = players.get(s)?.label || s;
    return `${r.ok ? "✓" : "✗"} ${name} : ${(r.ok ? r.output : r.error || "").toString().trim().slice(0, 300)}`;
  }).join("\n");
}
const anyFailed = results => Object.values(results).some(r => !r.ok);

// --- Décodage H.264 -----------------------------------------------------------------
function codecFromAnnexB(u8) {
  for (let i = 0; i + 4 < u8.length; i++) {
    if (u8[i] === 0 && u8[i + 1] === 0 && u8[i + 2] === 1 && (u8[i + 3] & 0x1f) === 7) {
      const hex = b => b.toString(16).padStart(2, "0");
      return "avc1." + hex(u8[i + 4]) + hex(u8[i + 5]) + hex(u8[i + 6]);
    }
  }
  return null;
}

const STATE_HINTS = {
  "unauthorized": "En attente d'autorisation.\nDéverrouillez le téléphone et acceptez « Autoriser le débogage USB ».",
  "offline": "Téléphone hors ligne.\nDébranchez puis rebranchez le câble.",
  "no permissions": "Accès USB refusé par Linux.\nVoir le README (règles udev).",
};
const SHORT_STATE = { "unauthorized": "À autoriser", "offline": "Hors ligne", "no permissions": "Accès USB refusé" };

class Player {
  constructor(dev) {
    this.serial = dev.serial;
    this.el = $("#thumbTpl").content.firstElementChild.cloneNode(true);
    this.canvas = $("canvas", this.el);       // miniature
    this.ctx = this.canvas.getContext("2d");
    this.stateEl = $(".thumb-state", this.el);
    this.pick = $(".thumb-pick", this.el);
    this.dotEl = $(".dot", this.el);
    this.status = "";
    this.width = 0; this.height = 0;
    this.decoder = null; this.codec = null; this.needKey = true;
    this.ws = null; this.closed = false; this.retry = null;
    this.recorder = null; this.recCanvas = null;

    this.el.addEventListener("click", e => { if (e.target !== this.pick) setFocus(this); });
    this.el.addEventListener("keydown", e => {
      if ((e.key === "Enter" || e.key === " ") && e.target === this.el) { e.preventDefault(); setFocus(this); }
    });
    this.pick.addEventListener("change", updateSelection);
    this.update(dev);
    $("#rail").appendChild(this.el);
  }

  get label() { return this.model || this.serial; }

  update(dev) {
    this.dev = dev;
    const brand = dev.brand && !(dev.model || "").toLowerCase().includes(dev.brand.toLowerCase()) ? dev.brand : "";
    this.model = [brand, dev.model].filter(Boolean).join(" ") || dev.serial;
    $(".name", this.el).textContent = this.model;
    this.el.title = `${this.model} · ${dev.serial}`;
    this.el.dataset.search = `${this.model} ${dev.serial} ${dev.manufacturer || ""}`.toLowerCase();
    if (dev.state !== "device") {
      this.stop();
      this.setStatus(STATE_HINTS[dev.state] || `État : ${dev.state}`, SHORT_STATE[dev.state] || dev.state);
    } else if (!this.ws && !this.retry) {
      this.connect();
    }
    this.dotEl.className = "dot " + (dev.state !== "device" ? "warn" : this.status ? "" : "ok");
    if (this === focused) renderFocusInfo();
  }

  setStatus(text, short) {
    this.status = text || "";
    this.stateEl.textContent = short || text || "";
    this.stateEl.hidden = !text;
    if (this.dev) this.dotEl.className = "dot " + (this.dev.state !== "device" ? "warn" : text ? "" : "ok");
    if (this === focused) { renderStageState(); renderFocusInfo(); }
  }

  connect() {
    if (!("VideoDecoder" in window)) {
      this.setStatus("Ce navigateur ne peut pas décoder la vidéo ici.\nOuvrez le panneau en HTTPS (ou sur localhost) avec Chrome, Edge ou Firefox récent.", "Vidéo indisponible");
      return;
    }
    this.closed = false;
    this.setStatus("Démarrage du flux vidéo…", "Démarrage…");
    const ws = new WebSocket(`${WS_BASE}/ws/stream/${encodeURIComponent(this.serial)}`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onmessage = ev => typeof ev.data === "string" ? this.onJSON(JSON.parse(ev.data)) : this.onFrame(ev.data);
    ws.onclose = () => {
      if (this.ws === ws) this.ws = null;
      this.resetDecoder();
      if (!this.closed && this.dev.state === "device") {
        if (!this.status) this.setStatus("Connexion perdue, nouvelle tentative…", "Reconnexion…");
        this.retry = setTimeout(() => { this.retry = null; this.connect(); }, 3000);
      }
    };
  }

  stop() {
    this.closed = true;
    clearTimeout(this.retry); this.retry = null;
    if (this.ws) { this.ws.close(); this.ws = null; }
    this.resetDecoder();
  }

  destroy() {
    this.stop();
    if (this.recorder) this.recorder.stop();
    this.el.remove();
  }

  onJSON(msg) {
    if (msg.type === "session") {
      this.width = msg.width; this.height = msg.height;
      this.needKey = true;
      if (this === focused) fitStage();
    } else if (msg.type === "error" || msg.type === "closed") {
      this.setStatus(msg.message, msg.type === "error" ? "Erreur" : "Arrêté");
    }
  }

  resetDecoder() {
    if (this.decoder && this.decoder.state !== "closed") { try { this.decoder.close(); } catch (e) { } }
    this.decoder = null; this.codec = null; this.needKey = true;
  }

  onFrame(buf) {
    const view = new DataView(buf);
    const key = (view.getUint8(0) & 1) === 1;
    const pts = Number(view.getBigUint64(1));
    const data = new Uint8Array(buf, 9);
    if (key) {
      const codec = codecFromAnnexB(data);
      if (codec && (codec !== this.codec || !this.decoder || this.decoder.state === "closed")) {
        this.resetDecoder();
        this.decoder = new VideoDecoder({
          output: frame => this.draw(frame),
          error: e => { console.warn(this.serial, e); this.resetDecoder(); },
        });
        this.decoder.configure({ codec, optimizeForLatency: true });
        this.codec = codec;
      }
      this.needKey = false;
    }
    if (this.needKey || !this.decoder || this.decoder.state !== "configured") return;
    try {
      this.decoder.decode(new EncodedVideoChunk({ type: key ? "key" : "delta", timestamp: pts, data }));
    } catch (e) {
      console.warn(e); this.resetDecoder();
    }
  }

  draw(frame) {
    const w = frame.displayWidth, h = frame.displayHeight;
    if (w !== this.width || h !== this.height) {
      this.width = w; this.height = h;
      if (this === focused) fitStage();
    }
    // Miniature : dessinée en petit pour rester légère même avec beaucoup de téléphones.
    const s = Math.min(1, THUMB_MAX_H / h);
    const tw = Math.max(1, Math.round(w * s)), th = Math.max(1, Math.round(h * s));
    if (this.canvas.width !== tw || this.canvas.height !== th) { this.canvas.width = tw; this.canvas.height = th; }
    this.ctx.drawImage(frame, 0, 0, tw, th);
    // Écran principal : en taille réelle, seulement pour le téléphone actif.
    if (this === focused) {
      const c = stage.canvas;
      if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
      stage.ctx.drawImage(frame, 0, 0, w, h);
    }
    if (this.recCanvas) {
      if (this.recCanvas.width !== w || this.recCanvas.height !== h) { this.recCanvas.width = w; this.recCanvas.height = h; }
      this.recCanvas.getContext("2d").drawImage(frame, 0, 0, w, h);
    }
    frame.close();
    if (this.status) this.setStatus("");
  }

  // Envoi d'un geste. Seul le téléphone actif en envoie ; en mode « Reproduire mes gestes »,
  // le serveur rejoue le geste sur les téléphones cochés.
  send(msg) {
    if (!this.ws || this.ws.readyState !== 1) return;
    if ($("#sync").checked) {
      const others = checkedSerials().filter(s => s !== this.serial);
      if (others.length) msg.to = [this.serial, ...others];
    }
    this.ws.send(JSON.stringify(msg));
  }

  toggleRecord() {
    if (this.recorder) { this.recorder.stop(); return; }
    if (!this.width) { toastErr(`${this.label} : pas encore d'image à enregistrer.`); return; }
    this.recCanvas = document.createElement("canvas");
    this.recCanvas.width = this.width; this.recCanvas.height = this.height;
    const stream = this.recCanvas.captureStream(30);
    const type = ["video/webm;codecs=vp9", "video/webm;codecs=vp8", "video/webm"].find(t => MediaRecorder.isTypeSupported(t));
    const rec = new MediaRecorder(stream, { mimeType: type, videoBitsPerSecond: 6_000_000 });
    const chunks = [];
    rec.ondataavailable = e => e.data.size && chunks.push(e.data);
    rec.onstop = () => {
      this.recorder = null; this.recCanvas = null;
      $(".thumb-badge", this.el).hidden = true;
      renderFocusInfo();
      download(new Blob(chunks, { type: "video/webm" }), `video-${this.label}-${stamp()}.webm`);
    };
    rec.start(1000);
    this.recorder = rec;
    $(".thumb-badge", this.el).hidden = false;
    renderFocusInfo();
  }
}

function stamp() { return new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19); }
function download(blob, name) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name.replace(/[^\w.-]+/g, "_");
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

// --- Écran principal -------------------------------------------------------------------
const stage = {
  canvas: $("#stageCanvas"),
  ctx: $("#stageCanvas").getContext("2d"),
  pointers: new Map(),   // pointerId -> id envoyé
  keys: new Map(),       // code -> message keydown
};

// Taille de l'écran : la plus grande qui tient dans la zone, au format du téléphone.
function fitStage() {
  const screen = $("#screen"), wrap = $("#screenWrap");
  const w = focused?.width || 1080, h = focused?.height || 2400;
  const W = wrap.clientWidth, H = wrap.clientHeight;
  if (!W || !H) return;
  const s = Math.min(W / w, H / h);
  screen.style.width = Math.floor(w * s) + "px";
  screen.style.height = Math.floor(h * s) + "px";
}
new ResizeObserver(fitStage).observe($("#screenWrap"));

function renderStageState() {
  const el = $("#stageState");
  el.textContent = focused?.status || "";
  el.hidden = !focused?.status;
}

function renderFocusInfo() {
  const p = focused;
  const has = !!p;
  for (const id of ["#stageBar", "#screen", "#navbar", "#stageHint", "#infoCard"]) $(id).hidden = !has;
  $("#emptyCard").hidden = has || players.size > 0;
  if (!has) return;
  const d = p.dev;
  $("#stageName").textContent = p.label;
  $("#stageMeta").textContent = [d.android && "Android " + d.android, d.transport === "wifi" ? "Wi-Fi" : "USB", d.serial].filter(Boolean).join(" · ");
  $("#infoState").textContent = d.state === "device" ? (p.status ? "Connexion…" : "En ligne") : (SHORT_STATE[d.state] || d.state);
  $("#infoAndroid").textContent = d.android ? `${d.android}${d.sdk ? " (API " + d.sdk + ")" : ""}` : "—";
  $("#infoScreen").textContent = d.screen || (p.width ? `${p.width}×${p.height}` : "—");
  $("#infoTransport").textContent = d.transport === "wifi" ? "Wi-Fi" : "USB";
  $("#infoSerial").textContent = d.serial;
  $("#infoSerial").title = d.serial;
  $("#wifiBtn").hidden = d.transport === "wifi";
  $("#shellBtn").hidden = !allowShell;
  $("#recBtn").classList.toggle("on", !!p.recorder);
  $("#recBtn").title = p.recorder ? "Arrêter l'enregistrement" : "Enregistrer une vidéo (WebM)";
}

function setFocus(p, opts = {}) {
  if (focused === p) return;
  releaseInputs();
  focused = p;
  for (const q of players.values()) q.el.classList.toggle("active", q === p);
  stage.canvas.width = 1; stage.canvas.height = 1;
  stage.ctx.clearRect(0, 0, 1, 1);
  $("#pkgList").textContent = "";
  if (p) {
    store.set("pf-focus", p.serial);
    if (!opts.quiet) p.el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
  }
  renderFocusInfo();
  renderStageState();
  updateSelection();
  fitStage();
}

// Relâche les doigts et touches encore appuyés avant de changer de téléphone.
function releaseInputs() {
  if (!focused) return;
  for (const [, id] of stage.pointers) focused.send({ t: "touch", a: 1, id, x: 0.5, y: 0.5 });
  for (const [, msg] of stage.keys) focused.send({ ...msg, a: 1, r: 0 });
  stage.pointers.clear(); stage.keys.clear();
}

function norm(ev) {
  const r = stage.canvas.getBoundingClientRect();
  return {
    x: Math.min(Math.max((ev.clientX - r.left) / r.width, 0), 1),
    y: Math.min(Math.max((ev.clientY - r.top) / r.height, 0), 1),
  };
}

function bindStageInput() {
  const c = stage.canvas;
  const send = msg => focused && focused.send(msg);
  c.addEventListener("contextmenu", e => e.preventDefault());
  c.addEventListener("pointerdown", e => {
    c.focus();
    if (e.pointerType === "mouse" && e.button === 2) { send({ t: "btn", b: "back" }); return; }
    if (e.pointerType === "mouse" && e.button === 1) { send({ t: "btn", b: "home" }); e.preventDefault(); return; }
    if (e.pointerType === "mouse" && e.button !== 0) return;
    c.setPointerCapture(e.pointerId);
    const id = e.pointerType === "mouse" ? POINTER_GENERIC_FINGER : e.pointerId;
    stage.pointers.set(e.pointerId, id);
    send({ t: "touch", a: 0, id, ...norm(e) });
    e.preventDefault();
  });
  c.addEventListener("pointermove", e => {
    if (!stage.pointers.has(e.pointerId)) return;
    send({ t: "touch", a: 2, id: stage.pointers.get(e.pointerId), ...norm(e) });
  });
  const up = e => {
    if (!stage.pointers.has(e.pointerId)) return;
    send({ t: "touch", a: 1, id: stage.pointers.get(e.pointerId), ...norm(e) });
    stage.pointers.delete(e.pointerId);
  };
  c.addEventListener("pointerup", up);
  c.addEventListener("pointercancel", up);
  c.addEventListener("wheel", e => {
    e.preventDefault();
    const clamp = v => Math.max(-16, Math.min(16, v));
    send({ t: "scroll", ...norm(e), h: clamp(-e.deltaX / 50), v: clamp(-e.deltaY / 50) });
  }, { passive: false });

  // Lettres, chiffres et espace : vraies touches Android (utile pour les jeux), selon le caractère
  // produit (marche en AZERTY). Les autres caractères partent comme du texte.
  const keyFromChar = ch => {
    if (/^[a-z]$/i.test(ch)) return 29 + ch.toLowerCase().charCodeAt(0) - 97;
    if (/^[0-9]$/.test(ch)) return 7 + Number(ch);
    if (ch === " ") return 62;
    return null;
  };
  c.addEventListener("keydown", async e => {
    if (e.key === "Tab" || e.key === "Escape") return;   // garder la navigation au clavier dans la page
    if ((e.ctrlKey || e.metaKey) && e.code === "KeyV") {
      e.preventDefault();
      try { const t = await navigator.clipboard.readText(); if (t) send({ t: "text", s: t }); } catch (err) { }
      return;
    }
    e.preventDefault();
    let msg;
    if (e.key.length === 1 && !e.ctrlKey && !e.altKey && !e.metaKey) {
      const k = keyFromChar(e.key);
      if (k === null) { send({ t: "text", s: e.key }); return; }
      msg = { t: "key", a: 0, k, shift: /[A-Z]/.test(e.key) };
    } else {
      msg = { t: "key", a: 0, code: e.code, shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey };
    }
    stage.keys.set(e.code, msg);
    send({ ...msg, r: e.repeat ? 1 : 0 });
  });
  c.addEventListener("keyup", e => {
    const msg = stage.keys.get(e.code);
    if (msg) { e.preventDefault(); stage.keys.delete(e.code); send({ ...msg, a: 1, r: 0 }); }
  });
  c.addEventListener("focus", () => $("#screen").classList.add("kbd"));
  c.addEventListener("blur", () => { $("#screen").classList.remove("kbd"); releaseInputs(); });

  for (const b of $$("[data-btn]")) b.addEventListener("click", () => send({ t: "btn", b: b.dataset.btn }));
  for (const b of $$("[data-act]")) b.addEventListener("click", () => focused && stageAction(b.dataset.act));
}

async function stageAction(act) {
  const p = focused;
  try {
    if (act === "shot") {
      const blob = await api(`/api/devices/${encodeURIComponent(p.serial)}/screenshot`);
      download(blob, `capture-${p.label}-${stamp()}.png`);
    } else if (act === "rec") {
      p.toggleRecord();
    } else if (act === "logs") {
      openLogs(p);
    } else if (act === "text") {
      $("#textTitle").textContent = "Taper un texte sur " + p.label;
      $("#textInput").value = "";
      $("#textDlg").showModal();
    } else if (act === "shell") {
      openShell(p);
    } else if (act === "full") {
      const el = $("#stageBody");
      if (document.fullscreenElement) await document.exitFullscreen();
      else await el.requestFullscreen();
    }
  } catch (e) { toastErr(`${p.label} : ${e.message}`); }
}

// --- Liste et sélection ---------------------------------------------------------------
function updateSelection() {
  const n = checkedSerials().length;
  $("#selCount").textContent = n; $("#iselCount").textContent = n;
  const others = checkedSerials().filter(s => s !== focused?.serial).length;
  const on = $("#sync").checked;
  $("#syncBanner").hidden = !on || !focused;
  $("#syncBannerText").textContent = others
    ? `Gestes reproduits sur ${others} autre${others > 1 ? "s" : ""} téléphone${others > 1 ? "s" : ""}`
    : "Reproduction activée : cochez les téléphones qui doivent suivre";
}

function applyFilter() {
  const q = $("#filter").value.trim().toLowerCase();
  for (const p of players.values()) p.el.hidden = !!q && !p.el.dataset.search.includes(q);
}

async function refresh() {
  let data;
  try { data = await api("/api/devices"); } catch (e) { setOffline("Serveur injoignable : " + e.message); return; }
  setOffline("");
  allowShell = data.allow_shell;
  if (data.adb_error && data.adb_error !== lastAdbError) toastErr("Erreur adb : " + data.adb_error);
  lastAdbError = data.adb_error || "";
  const seen = new Set();
  for (const dev of data.devices) {
    seen.add(dev.serial);
    const p = players.get(dev.serial);
    if (p) p.update(dev); else players.set(dev.serial, new Player(dev));
  }
  for (const [serial, p] of players) {
    if (seen.has(serial)) continue;
    p.destroy(); players.delete(serial);
    if (p === focused) focused = null;
  }
  const n = data.devices.length;
  const online = data.devices.filter(d => d.state === "device").length;
  $("#railCount").textContent = n;
  $("#headerCount").textContent = n ? `${online}/${n} en ligne` : "";
  $("#railEmpty").hidden = n > 0;
  $("#filter").hidden = n < 6;
  if (!focused && n) {
    const want = players.get(store.get("pf-focus") || "");
    setFocus(want || [...players.values()][0], { quiet: true });
  } else {
    renderFocusInfo();
  }
  applyFilter();
  updateSelection();
}
let lastAdbError = "";
let offlineToast = "";
function setOffline(text) {
  if (text && text !== offlineToast) toastErr(text);
  offlineToast = text;
}

// --- Actions ------------------------------------------------------------------------------
async function appAction(action) {
  const pkg = $("#pkg").value.trim();
  if (!pkg) { toastErr("Indiquez le nom du paquet de l'appli (ex. com.studio.monjeu)."); $("#pkg").focus(); return; }
  let serials;
  try { serials = targetsFor("scope"); } catch (e) { toastErr(e.message); return; }
  if (action === "clear") {
    const who = serials === "all" ? "tous les téléphones" : serials.length === 1 ? (players.get(serials[0])?.label || serials[0]) : `${serials.length} téléphones`;
    if (!confirm(`Effacer toutes les données de ${pkg} sur ${who} ?`)) return;
  }
  try {
    const r = (await postJSON(`/api/apps/${action}`, { package: pkg, serials })).results;
    toast(summarize(r), anyFailed(r) ? "err" : "");
  } catch (e) { toastErr(e.message); }
}

function bindPanel() {
  $("#launch").onclick = () => appAction("launch");
  $("#stop").onclick = () => appAction("stop");
  $("#clear").onclick = () => appAction("clear");
  $("#pkg").value = store.get("pf-pkg") || "";
  $("#pkg").addEventListener("change", () => store.set("pf-pkg", $("#pkg").value.trim()));
  $("#pkg").addEventListener("focus", async () => {
    if (!focused || $("#pkgList").childElementCount) return;
    try {
      const { packages } = await api(`/api/devices/${encodeURIComponent(focused.serial)}/packages`);
      const frag = document.createDocumentFragment();
      for (const p of packages) { const o = document.createElement("option"); o.value = p; frag.appendChild(o); }
      $("#pkgList").appendChild(frag);
    } catch (e) { }
  });

  $("#sync").addEventListener("change", updateSelection);
  $("#selectAll").onclick = () => { for (const p of players.values()) if (!p.el.hidden) p.pick.checked = true; updateSelection(); };
  $("#selectNone").onclick = () => { for (const p of players.values()) p.pick.checked = false; updateSelection(); };
  $("#filter").addEventListener("input", applyFilter);

  $("#wifiBtn").onclick = async () => {
    const p = focused; if (!p) return;
    if (!confirm(`Passer ${p.label} en ADB Wi-Fi (port 5555) ? Le téléphone doit être sur le même réseau.`)) return;
    try { toast((await postJSON(`/api/devices/${encodeURIComponent(p.serial)}/wifi`, {})).message + "\nVous pouvez maintenant débrancher le câble USB."); }
    catch (e) { toastErr(`${p.label} : ${e.message}`); }
  };
  $("#restartBtn").onclick = async () => {
    const p = focused; if (!p) return;
    try { await postJSON(`/api/devices/${encodeURIComponent(p.serial)}/restart`, {}); p.setStatus("Relance du flux vidéo…", "Relance…"); }
    catch (e) { toastErr(`${p.label} : ${e.message}`); }
  };

  $("#textGo").onclick = () => {
    const t = $("#textInput").value;
    if (t && focused) focused.send({ t: "text", s: t });
    $("#textDlg").close();
  };
  $("#textInput").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); $("#textGo").click(); } });
}

// --- Fenêtres ---------------------------------------------------------------------------------
function bindDialogs() {
  for (const b of $$("[data-close]")) b.addEventListener("click", () => b.closest("dialog").close());
  for (const d of $$("dialog")) d.addEventListener("click", e => { if (e.target === d) d.close(); });

  // Installation d'APK
  let apkFile = null;
  const setApk = f => {
    apkFile = f && f.name.toLowerCase().endsWith(".apk") ? f : null;
    $("#apkName").textContent = apkFile ? apkFile.name : "Choisir un fichier .apk";
    $("#installGo").disabled = !apkFile;
    if (f && !apkFile) toastErr("Ce fichier n'est pas un .apk.");
  };
  $("#openInstall").onclick = () => { setApk(null); $("#apk").value = ""; updateSelection(); $("#installDlg").showModal(); };
  $("#apk").onchange = e => setApk(e.target.files[0]);
  const drop = $("#drop");
  drop.addEventListener("dragover", e => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", e => { e.preventDefault(); drop.classList.remove("over"); setApk(e.dataTransfer.files[0]); });
  $("#installGo").onclick = async () => {
    if (!apkFile) return;
    let serials;
    try { serials = targetsFor("iscope"); } catch (e) { toastErr(e.message); return; }
    const fd = new FormData();
    fd.append("apk", apkFile);
    fd.append("serials", serials === "all" ? "all" : serials.join(","));
    const name = apkFile.name;
    $("#installDlg").close();
    toast(`Installation de ${name}…`);
    try {
      const r = (await api("/api/apps/install", { method: "POST", body: fd })).results;
      toast(`${name} :\n` + summarize(r), anyFailed(r) ? "err" : "");
    } catch (err) { toastErr(err.message); }
  };

  // adb connect
  $("#openConnect").onclick = () => { $("#connectDlg").showModal(); $("#addr").focus(); };
  const connect = async () => {
    const address = $("#addr").value.trim();
    if (!address) return;
    try { toast((await postJSON("/api/adb/connect", { address })).message); $("#connectDlg").close(); refresh(); }
    catch (e) { toastErr(e.message); }
  };
  $("#connectGo").onclick = connect;
  $("#addr").addEventListener("keydown", e => { if (e.key === "Enter") connect(); });

  // Logs
  $("#logReload").onclick = startLogs;
  $("#logFilter").oninput = () => { $("#logOut").textContent = ""; appendLog(logText.slice(-500_000)); };
  $("#logClear").onclick = () => { if (logWs) logWs.send("clear"); logText = ""; $("#logOut").textContent = ""; };
  $("#logSave").onclick = () => download(new Blob([logText], { type: "text/plain" }), `logcat-${logPlayer.label}-${stamp()}.txt`);
  $("#logDlg").addEventListener("close", () => { if (logWs) logWs.close(); logWs = null; });

  // Shell
  $("#shellRun").onclick = runShell;
  $("#shellCmd").addEventListener("keydown", e => { if (e.key === "Enter") runShell(); });
}

let logWs = null, logPlayer = null, logText = "";
function openLogs(player) {
  logPlayer = player;
  $("#logTitle").textContent = "Logs · " + player.label;
  if (!$("#logPkg").value) $("#logPkg").value = $("#pkg").value;
  $("#logDlg").showModal();
  startLogs();
}
function startLogs() {
  if (logWs) logWs.close();
  logText = ""; $("#logOut").textContent = "";
  const q = new URLSearchParams({ pkg: $("#logPkg").value.trim(), level: $("#logLevel").value });
  logWs = new WebSocket(`${WS_BASE}/ws/logcat/${encodeURIComponent(logPlayer.serial)}?${q}`);
  logWs.onmessage = ev => {
    logText += ev.data;
    if (logText.length > 2_000_000) logText = logText.slice(-1_500_000);
    appendLog(ev.data);
  };
}
function appendLog(chunk) {
  const out = $("#logOut");
  const filter = $("#logFilter").value.toLowerCase();
  const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 30;
  const frag = document.createDocumentFragment();
  for (const line of chunk.split("\n")) {
    if (!line || (filter && !line.toLowerCase().includes(filter))) continue;
    const span = document.createElement("span");
    const m = line.match(/^\S+\s+\S+\s+\d+\s+\d+\s+([VDIWEF])\s/);
    if (m) span.className = "log-" + m[1];
    span.textContent = line + "\n";
    frag.appendChild(span);
  }
  out.appendChild(frag);
  while (out.childElementCount > 5000) out.firstChild.remove();
  if (atBottom) out.scrollTop = out.scrollHeight;
}

let shellPlayer = null;
function openShell(player) {
  shellPlayer = player;
  $("#shellTitle").textContent = "adb shell · " + player.label;
  $("#shellDlg").showModal();
  $("#shellCmd").focus();
}
async function runShell() {
  const cmd = $("#shellCmd").value.trim();
  if (!cmd) return;
  const out = $("#shellOut");
  out.textContent += `$ ${cmd}\n`;
  $("#shellCmd").value = "";
  try {
    const r = await postJSON(`/api/devices/${encodeURIComponent(shellPlayer.serial)}/shell`, { cmd });
    out.textContent += r.output + (r.code ? `[code ${r.code}]\n` : "");
  } catch (e) { out.textContent += e.message + "\n"; }
  out.scrollTop = out.scrollHeight;
}

// --- Thème -----------------------------------------------------------------------------------
function currentTheme() {
  return document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
}
function renderThemeIcon() { $("#themeIcon").setAttribute("href", currentTheme() === "dark" ? "#i-sun" : "#i-moon"); }
$("#themeBtn").onclick = () => {
  const t = currentTheme() === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t;
  store.set("pf-theme", t);
  renderThemeIcon();
};

// Raccourci : Alt + flèche haut/bas pour passer au téléphone précédent/suivant.
document.addEventListener("keydown", e => {
  if (!e.altKey || (e.key !== "ArrowDown" && e.key !== "ArrowUp")) return;
  const list = [...players.values()].filter(p => !p.el.hidden);
  if (!list.length) return;
  e.preventDefault();
  const i = list.indexOf(focused);
  const next = list[(i + (e.key === "ArrowDown" ? 1 : list.length - 1)) % list.length];
  setFocus(next);
});

renderThemeIcon();
bindStageInput();
bindPanel();
bindDialogs();
renderFocusInfo();
refresh();
setInterval(refresh, 3000);
