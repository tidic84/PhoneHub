"use strict";
// Panneau Phone Farm : affichage des téléphones (WebCodecs H.264) et envoi des gestes.

const $ = (sel, root = document) => root.querySelector(sel);
const players = new Map();      // serial -> Player
let allowShell = false;
const WS_BASE = (location.protocol === "https:" ? "wss://" : "ws://") + location.host;
const POINTER_GENERIC_FINGER = -2;

function notice(text) {
  const el = $("#notice");
  el.textContent = text || "";
  el.hidden = !text;
}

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

function selectedSerials() {
  return [...players.values()].filter(p => p.sel.checked).map(p => p.serial);
}
function targets() {
  const s = selectedSerials();
  return s.length ? s : "all";
}
function summarize(results) {
  return Object.entries(results).map(([s, r]) => {
    const name = players.get(s)?.label || s;
    return `${r.ok ? "✅" : "❌"} ${name} : ${(r.ok ? r.output : r.error || "").toString().trim().slice(0, 300)}`;
  }).join("\n");
}

// --- Décodage H.264 -----------------------------------------------------------
function codecFromAnnexB(u8) {
  for (let i = 0; i + 4 < u8.length; i++) {
    if (u8[i] === 0 && u8[i + 1] === 0 && u8[i + 2] === 1 && (u8[i + 3] & 0x1f) === 7) {
      const hex = b => b.toString(16).padStart(2, "0");
      return "avc1." + hex(u8[i + 4]) + hex(u8[i + 5]) + hex(u8[i + 6]);
    }
  }
  return null;
}

class Player {
  constructor(dev) {
    this.serial = dev.serial;
    this.tile = $("#tileTpl").content.firstElementChild.cloneNode(true);
    this.canvas = $("canvas", this.tile);
    this.ctx = this.canvas.getContext("2d");
    this.overlay = $(".overlay", this.tile);
    this.sel = $(".sel", this.tile);
    this.width = 0; this.height = 0;
    this.decoder = null; this.codec = null; this.needKey = true;
    this.ws = null; this.closed = false; this.retry = null;
    this.pointers = new Map();
    this.recorder = null;
    this.sel.addEventListener("change", () => this.tile.classList.toggle("selected", this.sel.checked));
    this.update(dev);
    this.bindInput();
    this.bindTools();
    $("#grid").appendChild(this.tile);
  }

  get label() { return this.model || this.serial; }

  update(dev) {
    this.dev = dev;
    this.model = [dev.brand && !dev.model.toLowerCase().includes(dev.brand.toLowerCase()) ? dev.brand : "", dev.model]
      .filter(Boolean).join(" ") || dev.serial;
    $(".model", this.tile).textContent = this.model;
    $(".meta", this.tile).textContent =
      `${dev.android ? "Android " + dev.android + " · " : ""}${dev.transport === "wifi" ? "Wi-Fi" : "USB"} · ${dev.serial}`;
    $(".shell-btn", this.tile).hidden = !allowShell;
    if (dev.state !== "device") {
      this.stop();
      const hints = {
        "unauthorized": "En attente d'autorisation.\nDéverrouillez le téléphone et acceptez « Autoriser le débogage USB ».",
        "offline": "Téléphone hors ligne.\nDébranchez/rebranchez le câble.",
        "no permissions": "Accès USB refusé par Linux.\nVoir le README (règles udev, groupe plugdev).",
      };
      this.showOverlay(hints[dev.state] || `État : ${dev.state}`);
    } else if (!this.ws && !this.retry) {
      this.connect();
    }
  }

  showOverlay(text) {
    this.overlay.textContent = text;
    this.overlay.hidden = !text;
  }

  connect() {
    if (!("VideoDecoder" in window)) {
      this.showOverlay("Ce navigateur ne peut pas décoder la vidéo ici.\nOuvrez le panneau en HTTPS (ou sur localhost) avec Chrome, Edge ou Firefox récent.");
      return;
    }
    this.closed = false;
    this.showOverlay("Démarrage du flux vidéo…");
    const ws = new WebSocket(`${WS_BASE}/ws/stream/${encodeURIComponent(this.serial)}`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onmessage = ev => typeof ev.data === "string" ? this.onJSON(JSON.parse(ev.data)) : this.onFrame(ev.data);
    ws.onclose = () => {
      if (this.ws === ws) this.ws = null;
      this.resetDecoder();
      if (!this.closed && this.dev.state === "device") {
        if (this.overlay.hidden) this.showOverlay("Connexion perdue, nouvelle tentative…");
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

  destroy() { this.stop(); this.tile.remove(); }

  onJSON(msg) {
    if (msg.type === "session") {
      this.width = msg.width; this.height = msg.height;
      this.canvas.width = msg.width; this.canvas.height = msg.height;
      this.needKey = true;
    } else if (msg.type === "error" || msg.type === "closed") {
      this.showOverlay(msg.message);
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
    if (this.canvas.width !== w || this.canvas.height !== h) { this.canvas.width = w; this.canvas.height = h; }
    this.ctx.drawImage(frame, 0, 0, w, h);
    frame.close();
    if (!this.overlay.hidden) this.showOverlay("");
  }

  // --- Entrées ---------------------------------------------------------------
  send(msg) {
    if (!this.ws || this.ws.readyState !== 1) return;
    if ($("#sync").checked) {
      const others = selectedSerials().filter(s => s !== this.serial);
      if (others.length) msg.to = [this.serial, ...others];
    }
    this.ws.send(JSON.stringify(msg));
  }

  norm(ev) {
    const r = this.canvas.getBoundingClientRect();
    return {
      x: Math.min(Math.max((ev.clientX - r.left) / r.width, 0), 1),
      y: Math.min(Math.max((ev.clientY - r.top) / r.height, 0), 1),
    };
  }

  bindInput() {
    const c = this.canvas;
    c.addEventListener("contextmenu", e => e.preventDefault());
    c.addEventListener("pointerdown", e => {
      c.focus();
      if (e.pointerType === "mouse" && e.button === 2) { this.send({ t: "btn", b: "back" }); return; }
      if (e.pointerType === "mouse" && e.button === 1) { this.send({ t: "btn", b: "home" }); e.preventDefault(); return; }
      if (e.pointerType === "mouse" && e.button !== 0) return;
      c.setPointerCapture(e.pointerId);
      const id = e.pointerType === "mouse" ? POINTER_GENERIC_FINGER : e.pointerId;
      this.pointers.set(e.pointerId, id);
      this.send({ t: "touch", a: 0, id, ...this.norm(e) });
      e.preventDefault();
    });
    c.addEventListener("pointermove", e => {
      if (!this.pointers.has(e.pointerId)) return;
      this.send({ t: "touch", a: 2, id: this.pointers.get(e.pointerId), ...this.norm(e) });
    });
    const up = e => {
      if (!this.pointers.has(e.pointerId)) return;
      this.send({ t: "touch", a: 1, id: this.pointers.get(e.pointerId), ...this.norm(e) });
      this.pointers.delete(e.pointerId);
    };
    c.addEventListener("pointerup", up);
    c.addEventListener("pointercancel", up);
    c.addEventListener("wheel", e => {
      e.preventDefault();
      const clamp = v => Math.max(-16, Math.min(16, v));
      this.send({ t: "scroll", ...this.norm(e), h: clamp(-e.deltaX / 50), v: clamp(-e.deltaY / 50) });
    }, { passive: false });

    // Lettres, chiffres et espace : vraies touches Android (utile pour les jeux), selon le caractère
    // produit (marche en AZERTY). Le reste des caractères est envoyé comme du texte.
    const keyFromChar = ch => {
      if (/^[a-z]$/i.test(ch)) return 29 + ch.toLowerCase().charCodeAt(0) - 97;
      if (/^[0-9]$/.test(ch)) return 7 + Number(ch);
      if (ch === " ") return 62;
      return null;
    };
    const down = new Map();
    c.addEventListener("keydown", async e => {
      if ((e.ctrlKey || e.metaKey) && e.code === "KeyV") {
        e.preventDefault();
        try { const t = await navigator.clipboard.readText(); if (t) this.send({ t: "text", s: t }); } catch (err) { }
        return;
      }
      e.preventDefault();
      let msg;
      if (e.key.length === 1 && !e.ctrlKey && !e.altKey && !e.metaKey) {
        const k = keyFromChar(e.key);
        if (k === null) { this.send({ t: "text", s: e.key }); return; }
        msg = { t: "key", a: 0, k, shift: /[A-Z]/.test(e.key) };
      } else {
        msg = { t: "key", a: 0, code: e.code, shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey };
      }
      down.set(e.code, msg);
      this.send({ ...msg, r: e.repeat ? 1 : 0 });
    });
    c.addEventListener("keyup", e => {
      e.preventDefault();
      const msg = down.get(e.code);
      if (msg) { down.delete(e.code); this.send({ ...msg, a: 1, r: 0 }); }
    });
  }

  bindTools() {
    for (const b of this.tile.querySelectorAll("[data-btn]")) {
      b.addEventListener("click", () => this.send({ t: "btn", b: b.dataset.btn }));
    }
    for (const b of this.tile.querySelectorAll("[data-act]")) {
      b.addEventListener("click", () => this.action(b.dataset.act, b));
    }
  }

  async action(act, btn) {
    try {
      if (act === "shot") {
        const blob = await api(`/api/devices/${encodeURIComponent(this.serial)}/screenshot`);
        download(blob, `capture-${this.label}-${stamp()}.png`);
      } else if (act === "rec") {
        this.toggleRecord(btn);
      } else if (act === "logs") {
        openLogs(this);
      } else if (act === "text") {
        const t = prompt(`Texte à taper sur ${this.label} :`);
        if (t) this.send({ t: "text", s: t });
      } else if (act === "shell") {
        openShell(this);
      } else if (act === "wifi") {
        if (!confirm(`Passer ${this.label} en ADB Wi-Fi (port 5555) ? Le téléphone doit être sur le même réseau.`)) return;
        const r = await postJSON(`/api/devices/${encodeURIComponent(this.serial)}/wifi`, {});
        notice(r.message + "\nVous pouvez maintenant débrancher le câble USB.");
      } else if (act === "big") {
        this.tile.classList.toggle("big");
      }
    } catch (e) { notice(`${this.label} : ${e.message}`); }
  }

  toggleRecord(btn) {
    if (this.recorder) { this.recorder.stop(); return; }
    const stream = this.canvas.captureStream(30);
    const type = ["video/webm;codecs=vp9", "video/webm;codecs=vp8", "video/webm"].find(t => MediaRecorder.isTypeSupported(t));
    const rec = new MediaRecorder(stream, { mimeType: type, videoBitsPerSecond: 6_000_000 });
    const chunks = [];
    rec.ondataavailable = e => e.data.size && chunks.push(e.data);
    rec.onstop = () => {
      this.recorder = null; btn.classList.remove("on");
      download(new Blob(chunks, { type: "video/webm" }), `video-${this.label}-${stamp()}.webm`);
    };
    rec.start(1000);
    this.recorder = rec; btn.classList.add("on");
  }
}

function stamp() { return new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19); }
function download(blob, name) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name.replace(/[^\w.-]+/g, "_");
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

// --- Liste des téléphones -------------------------------------------------------
async function refresh() {
  let data;
  try { data = await api("/api/devices"); } catch (e) { notice("Serveur injoignable : " + e.message); return; }
  allowShell = data.allow_shell;
  if (data.adb_error) notice("Erreur adb : " + data.adb_error);
  const seen = new Set();
  for (const dev of data.devices) {
    seen.add(dev.serial);
    const p = players.get(dev.serial);
    if (p) p.update(dev); else players.set(dev.serial, new Player(dev));
  }
  for (const [serial, p] of players) if (!seen.has(serial)) { p.destroy(); players.delete(serial); }
  $("#count").textContent = `· ${data.devices.length} téléphone(s)`;
  $("#empty").hidden = data.devices.length > 0;
}

// --- Barre du haut ----------------------------------------------------------------
$("#selectAll").onclick = () => {
  const all = [...players.values()];
  const v = !all.every(p => p.sel.checked);
  for (const p of all) { p.sel.checked = v; p.tile.classList.toggle("selected", v); }
};

async function appAction(action) {
  const pkg = $("#pkg").value.trim();
  if (!pkg) { notice("Indiquez le nom du paquet de l'appli (ex. com.studio.monjeu)."); return; }
  if (action === "clear" && !confirm(`Effacer toutes les données de ${pkg} sur les téléphones visés ?`)) return;
  try { notice(summarize((await postJSON(`/api/apps/${action}`, { package: pkg, serials: targets() })).results)); }
  catch (e) { notice(e.message); }
}
$("#launch").onclick = () => appAction("launch");
$("#stop").onclick = () => appAction("stop");
$("#clear").onclick = () => appAction("clear");

$("#pkg").addEventListener("focus", async () => {
  const first = selectedSerials()[0] || [...players.keys()][0];
  if (!first || $("#pkgList").childElementCount) return;
  try {
    const { packages } = await api(`/api/devices/${encodeURIComponent(first)}/packages`);
    for (const p of packages) { const o = document.createElement("option"); o.value = p; $("#pkgList").appendChild(o); }
  } catch (e) { }
});

$("#apk").onchange = async e => {
  const file = e.target.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("apk", file);
  fd.append("serials", targets() === "all" ? "all" : targets().join(","));
  notice(`Installation de ${file.name}…`);
  try { notice("Installation terminée :\n" + summarize((await api("/api/apps/install", { method: "POST", body: fd })).results)); }
  catch (err) { notice(err.message); }
  e.target.value = "";
};

$("#connect").onclick = async () => {
  const address = $("#addr").value.trim();
  if (!address) return;
  try { notice((await postJSON("/api/adb/connect", { address })).message); refresh(); } catch (e) { notice(e.message); }
};

// --- Logs ---------------------------------------------------------------------------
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
$("#logReload").onclick = startLogs;
$("#logFilter").oninput = () => { $("#logOut").textContent = ""; appendLog(logText.slice(-500_000)); };
$("#logClear").onclick = () => { if (logWs) logWs.send("clear"); logText = ""; $("#logOut").textContent = ""; };
$("#logSave").onclick = () => download(new Blob([logText], { type: "text/plain" }), `logcat-${logPlayer.label}-${stamp()}.txt`);
$("#logClose").onclick = () => $("#logDlg").close();
$("#logDlg").addEventListener("close", () => { if (logWs) logWs.close(); logWs = null; });

// --- Shell ----------------------------------------------------------------------------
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
  try {
    const r = await postJSON(`/api/devices/${encodeURIComponent(shellPlayer.serial)}/shell`, { cmd });
    out.textContent += r.output + (r.code ? `[code ${r.code}]\n` : "");
  } catch (e) { out.textContent += e.message + "\n"; }
  out.scrollTop = out.scrollHeight;
}
$("#shellRun").onclick = runShell;
$("#shellCmd").addEventListener("keydown", e => { if (e.key === "Enter") runShell(); });
$("#shellClose").onclick = () => $("#shellDlg").close();

refresh();
setInterval(refresh, 3000);
