import * as THREE from "three";
import { OrbitControls } from "/static/vendor/OrbitControls.js";
import { PLYLoader } from "/static/vendor/PLYLoader.js";
import { RGBELoader } from "/static/vendor/RGBELoader.js";

const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch {} throw new Error(m); }
  return r.headers.get("content-type")?.includes("json") ? r.json() : r;
}
const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
function toast(msg, ms = 3500) { const t = $("#toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), ms); }
// in-app confirmation dialog (2026-11-20, user: the browser's confirm() "looks bad"): ask({title, text, ok, kind})
// -> Promise<boolean>; kind "danger" | "warn" colours the OK button; Esc / backdrop / Cancel = false
function ask({ title, text = "", ok = "OK", cancel = "Cancel", kind = "" }) {
  return new Promise((res) => {
    const dlg = $("#dlg");
    $("#dlgTitle").textContent = title; $("#dlgText").textContent = text; $("#dlgText").classList.toggle("hidden", !text);
    $("#dlgIcon").className = "dlg-icon " + kind; $("#dlgIcon").innerHTML = kind === "danger" ? "&#9888;" : kind === "warn" ? "&#9888;" : "?";
    const okB = $("#dlgOk"), noB = $("#dlgCancel"); okB.textContent = ok; noB.textContent = cancel || ""; noB.classList.toggle("hidden", !cancel);   // cancel: null = a message, one button
    okB.className = kind === "danger" ? "danger" : kind === "warn" ? "warnbtn" : "primary";
    const done = (v) => { dlg.close(); okB.onclick = noB.onclick = dlg.oncancel = dlg.onclick = null; res(v); };
    okB.onclick = () => done(true); noB.onclick = () => done(false);
    dlg.oncancel = (e) => { e.preventDefault(); done(false); };
    dlg.onclick = (e) => { if (e.target === dlg) done(false); };   // click on the backdrop
    dlg.showModal(); (cancel ? noB : okB).focus();
  });
}
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const store = {   // per-viewer settings (overlay layers, detail, custom values); the app works without them
  get(k, d) { try { const v = localStorage.getItem("u1_" + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("u1_" + k, JSON.stringify(v)); } catch {} },
};
const QS = new URLSearchParams(location.search);
// version + update chip (2026-11-24 user: "notifying about updates from github releases. simple prompt, not bothersome"):
// the server checks GitHub at most once a day; a newer release shows a small header chip until dismissed for that version
async function checkVersion() {
  try {
    const v = await api("/api/version"); $("#appVer").textContent = "v" + v.version;
    if (v.update) { $("#updOpen").textContent = `Update: v${v.latest}`; $("#updChip").classList.remove("hidden"); }
  } catch {}
}
$("#updOpen").onclick = async (e) => { e.preventDefault(); try { toast((await post("/api/version/open")).msg); } catch (err) { toast(err.message, 6000); } };
$("#updX").onclick = async () => { $("#updChip").classList.add("hidden"); try { await post("/api/version/dismiss"); } catch {} };
checkVersion(); setTimeout(checkVersion, 20000);   // the first start's check runs in the background: look again shortly

// ------------------------------------------------------------------ views (2026-11-20: "Camera & tools" is part of Scan)
let view = "scan";
$$("nav button").forEach((b) => b.onclick = () => showView(b.dataset.view));
function showView(v) {
  if (v === "live") v = "scan";   // old deep links
  view = v;
  $$("nav button").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
  $$(".view").forEach((s) => s.classList.toggle("active", s.id === "view-" + v));
  if (v === "scan") { guideTick(); drawOverlay(); try { padRecent(); } catch {} }   // columns known once shown
  if (v === "scans") loadScans();
  if (v === "jobs") renderJobs();
  if (v === "setup") kitTick(); else for (const id of ["kVid", "kBgVid"]) { const kv = document.getElementById(id); if (kv && !kv.paused) kv.pause(); }
  if (v === "scans" && viewer) viewer.resize();
}

// ------------------------------------------------------------------ status
let STATUS = null, JOBS = [];
async function pollStatus() {
  try {
    const s = await api("/api/status"); STATUS = s.printer; JOBS = s.jobs;
    const p = STATUS, chip = $("#pChip");
    if (s.camera !== CAMMODE) { CAMMODE = s.camera; applyCamMode(); }
    if (!p.ok) { chip.textContent = p.setup ? "no printer set up" : p.pending ? "connecting…" : "printer offline"; chip.className = "chip " + (p.pending ? "" : "bad"); }
    else {
      const homed = p.homed === "xyz";
      // one word, the state that matters (2026-11-20 user: "this should just say printing")
      chip.textContent = p.klipper !== "ready" ? `Klipper ${p.klipper}` : p.print_state === "printing" ? "printing" : p.print_state === "paused" ? "paused" : !homed ? "not homed" : "ready";
      chip.className = "chip " + (p.klipper !== "ready" ? "bad" : ["printing", "paused"].includes(p.print_state) ? "warn" : "ok");   // not homed: Start homes
      $("#zChip").textContent = `X ${p.pos[0].toFixed(1)}  Y ${p.pos[1].toFixed(1)}  Z ${p.pos[2].toFixed(2)}`;
    }
    $("#zChip").classList.toggle("hidden", !p.ok || !p.pos);
    $("#camChip").classList.toggle("hidden", !(p.ok && p.camera));   // not read while the printer prints: no empty chip
    if (p.ok && p.camera) $("#camChip").textContent = `exp ${p.camera.exposure} · gain ${p.camera.analogue_gain}`;
    const running = JOBS.filter((j) => j.running);
    $("#jobBadge").textContent = running.length; $("#jobBadge").classList.toggle("hidden", !running.length);
    if (view === "jobs") renderJobs();
  } catch (e) { $("#pChip").textContent = "app backend offline"; $("#pChip").className = "chip bad"; $("#zChip").classList.add("hidden"); $("#camChip").classList.add("hidden"); }
}
setInterval(pollStatus, 1000); pollStatus();

$("#estop").onclick = async () => {
  if (!await ask({ title: "Emergency stop?", text: "Motors and heaters go off at once. Klipper then needs a firmware restart.", ok: "Emergency stop", kind: "danger" })) return;
  try { toast((await post("/api/estop")).msg); } catch (e) { toast("E-stop failed: " + e.message); }
};

// ------------------------------------------------------------------ camera: WebRTC straight from the printer (LAN)
const gVideo = $("#gVideo"), gSnap = $("#gSnap"), gOverlay = $("#gOverlay"), gMsg = $("#gMsg");
let pc = null, source = "webrtc", snapTimer = null, reconnect = null, CAMMODE = undefined;
const camMsg = (t) => { gMsg.textContent = t || ""; gMsg.classList.toggle("hidden", !t); };
// 2026-11-21: the printer can end the stream with the connection going "closed" (not failed/disconnected), which left a
// black frozen video. Any end of the current connection reconnects, and a watchdog restarts it when no new frame
// arrived for 6 s. Each attempt has its own generation so a late callback of an old connection does nothing.
let rtcGen = 0;
// 2026-11-24 (Fedora test, user's report): the printer's WebRTC stream is H.264 only, and the Linux window (pip Qt
// WebEngine) has no H.264 decoder: the video is rejected. Without H.264 the window uses snapshots, 2 per second.
const H264 = (() => { try { return ((RTCRtpReceiver.getCapabilities && RTCRtpReceiver.getCapabilities("video")) || { codecs: [] }).codecs.some((c) => /h264/i.test(c.mimeType)); } catch { return false; } })();
async function rtcStart() {
  rtcStop(); camMsg("connecting to the camera…"); watchRtc();
  const gen = ++rtcGen, lost = (why) => {
    if (gen !== rtcGen || source !== "webrtc") return;
    camMsg(`camera ${why}, reconnecting…`); clearTimeout(reconnect); reconnect = setTimeout(rtcStart, 2000);
  };
  try {
    const offer = await post("/api/webrtc", { type: "request", iceServers: [], keepAlive: true });
    if (gen !== rtcGen) return;
    if (!offer || offer.error || !offer.sdp) throw new Error((offer && offer.error) || "no answer from the camera");   // e.g. "max clients reached"
    const me = new RTCPeerConnection({ iceServers: [] }); pc = me; me.remote_pc_id = offer.id;
    me.onconnectionstatechange = () => {
      if (pc !== me) return;
      if (me.connectionState === "connected") camMsg("");
      if (["failed", "disconnected", "closed"].includes(me.connectionState)) lost("connection lost");
    };
    me.ondatachannel = (ev) => { if (ev.channel.label === "keepalive") ev.channel.onmessage = () => { try { ev.channel.send("pong"); } catch {} }; };
    me.addTransceiver("video", { direction: "recvonly" });
    me.ontrack = (ev) => { if (pc === me && ev.streams[0]) { gVideo.srcObject = ev.streams[0]; ev.track.onended = () => lost("stream ended"); } };
    me.onicecandidate = (ev) => { if (ev.candidate) post("/api/webrtc", { type: "remote_candidate", id: me.remote_pc_id, candidates: [ev.candidate] }).catch(() => {}); };
    await me.setRemoteDescription(offer);
    const ans = await me.createAnswer(); await me.setLocalDescription(ans);
    if (gen !== rtcGen) return;
    await post("/api/webrtc", { type: me.localDescription.type, id: me.remote_pc_id, sdp: me.localDescription.sdp });
  } catch (e) { if (gen === rtcGen) { camMsg("camera: " + e.message + " (retrying)"); reconnect = setTimeout(rtcStart, 3000); } }
}
// stall watchdog: frames decoded must keep going up while the live video is shown
let rtcFrames = -1, rtcFramesT = performance.now();
setInterval(() => {
  if (source !== "webrtc" || !pc || !gVideo.srcObject || document.hidden || view !== "scan") { rtcFramesT = performance.now(); rtcFrames = -1; return; }
  const q = gVideo.getVideoPlaybackQuality ? gVideo.getVideoPlaybackQuality().totalVideoFrames : -1;
  if (q !== rtcFrames) { rtcFrames = q; rtcFramesT = performance.now(); return; }
  if (performance.now() - rtcFramesT > 6000 && pc.connectionState !== "connecting" && pc.connectionState !== "new") {
    rtcFramesT = performance.now(); camMsg("camera stalled, reconnecting…"); rtcStart();
  }
}, 1000);
let rtcWatch = null;
function watchRtc() {   // no video 10 s after live video was chosen -> snapshots (and say so)
  // 2026-11-24 (user's Fedora report): the retries (every 2-3 s) restarted this timer, so it never fired: started once
  // and only cleared when the source changes (setSource)
  if (rtcWatch) return;
  rtcWatch = setTimeout(() => { rtcWatch = null; if (source === "webrtc" && !gVideo.videoWidth) { toast("Live video did not start: using snapshots", 6000); $("#source").value = "snap"; setSource("snap"); } }, 10000);
}
setInterval(() => post("/api/clientlog", { source, rtc: pc ? pc.connectionState : null, ice: pc ? pc.iceConnectionState : null, vw: gVideo.videoWidth, vh: gVideo.videoHeight,
  t: gVideo.currentTime, frames: gVideo.getVideoPlaybackQuality ? gVideo.getVideoPlaybackQuality().totalVideoFrames : null, gen: rtcGen,
  track: TRACK ? { used: TRACK.used, ms: TRACK.ms } : null }).catch(() => {}), 3000);
function rtcStop() { clearTimeout(reconnect); rtcGen++; if (pc) { const old = pc; pc = null; try { old.close(); } catch {} } gVideo.srcObject = null; rtcFrames = -1; }
function snapStart() {
  rtcStop(); camMsg("");
  const tick = () => { const im = new Image(); im.onload = () => { gSnap.src = im.src; }; im.src = "/api/snapshot?t=" + Date.now(); };
  tick(); snapTimer = setInterval(tick, CAMMODE === "stock" ? 250 : H264 ? 1000 : 500);   // stock camera: new frames ~5/s; no live video here: 2/s
}
function setSource(s) {
  if (s === "webrtc" && !H264) { s = "snap"; $("#source").value = "snap"; }   // this window cannot show the printer's video
  source = s; clearInterval(snapTimer); clearTimeout(rtcWatch); rtcWatch = null;
  gVideo.classList.toggle("hidden", s !== "webrtc"); gSnap.classList.toggle("hidden", s !== "snap");
  s === "webrtc" ? rtcStart() : snapStart();
}
$("#source").onchange = (e) => { store.set("source", e.target.value); setSource(e.target.value); };
$("#source").value = QS.get("source") || store.get("source", "webrtc"); setSource($("#source").value);
// 2026-11-23: the stock firmware has no live video: snapshots (~5 per second); no camera at all: say where to fix it
function applyCamMode() {
  const opt = $('#source option[value="webrtc"]'), stock = CAMMODE === "stock";
  opt.disabled = stock || !H264; opt.hidden = stock || !H264;
  $('#source option[value="snap"]').textContent = stock ? "snapshots (stock firmware)" : H264 ? "snapshots (1 fps)" : "snapshots (2 per second)";
  if (stock && source !== "snap") { $("#source").value = "snap"; setSource("snap"); }
  else if (stock) setSource("snap");   // restart the timer at the stock rate
  else if (CAMMODE === "extended" && source === "snap" && store.get("source", "webrtc") === "webrtc" && H264) { $("#source").value = "webrtc"; setSource("webrtc"); }
  else if (!H264) { $("#source").value = "snap"; setSource("snap"); }   // the 2-per-second rate
  if (CAMMODE === null && STATUS && STATUS.setup) camMsg("No printer set up: Setup, step 1");
}

// overlay menu
$("#layersBtn").onclick = (e) => { e.stopPropagation(); $("#layersPop").classList.toggle("hidden"); };
document.addEventListener("click", (e) => { if (!e.target.closest(".pop-wrap")) $("#layersPop").classList.add("hidden"); });

// ------------------------------------------------------------------ tracking + overlay
const LAYERS = Object.assign({ keepin: true, markers: false, disc: false, drives: false, toolhead: false, gantry: false }, store.get("layers", {}));
delete LAYERS.hull;   // 2026-11-21: hull overlay removed (user: "no point")
$$("[data-layer]").forEach((c) => { c.checked = !!LAYERS[c.dataset.layer]; c.onchange = () => { LAYERS[c.dataset.layer] = c.checked; store.set("layers", LAYERS); drawOverlay(); }; });
let TRACK = null, trackT = 0, trackBusy = false, nTrack = 0, t0Track = performance.now();
const grab = document.createElement("canvas");
async function trackOnce() {
  if (trackBusy || view !== "scan") return;
  const el = source === "webrtc" ? gVideo : gSnap;
  const w = source === "webrtc" ? gVideo.videoWidth : gSnap.naturalWidth, h = source === "webrtc" ? gVideo.videoHeight : gSnap.naturalHeight;
  if (!w || !h) return;
  trackBusy = true;
  try {
    grab.width = w; grab.height = h; grab.getContext("2d").drawImage(el, 0, 0, w, h);
    const blob = await new Promise((r) => grab.toBlob(r, "image/jpeg", 0.92));
    const res = await (await fetch("/api/track", { method: "POST", body: blob })).json();
    if (!res.busy) { TRACK = res; trackT = performance.now(); nTrack++; drawOverlay(); showTrack(); }
  } catch (e) { console.error("track:", e); }
  trackBusy = false;
}
let trackTimer = null;
function setTrackRate(ms) { clearInterval(trackTimer); if (+ms > 0) trackTimer = setInterval(trackOnce, +ms); else { TRACK = null; drawOverlay(); showTrack(); } }
$("#trackRate").value = String(store.get("track", 500)); setTrackRate($("#trackRate").value);
$("#trackRate").onchange = (e) => { store.set("track", +e.target.value); setTrackRate(e.target.value); };
setInterval(() => {
  const dt = (performance.now() - t0Track) / 1000; $("#fps").textContent = `${(nTrack / dt).toFixed(1)} tracks/s` + (TRACK ? ` · ${TRACK.ms} ms` : "");
  nTrack = 0; t0Track = performance.now();
}, 2000);
function showTrack() {
  const t = TRACK, el = $("#tInfo");
  if (!t) { el.textContent = ""; return; }
  el.textContent = t.cx === undefined ? ""   // 2026-11-22 user: redundant with step 1 (which shows the marker count)
    : `${t.theta.toFixed(1)}° · centre ${t.cx.toFixed(1)}, ${t.cy.toFixed(1)} · disc top ${t.h.toFixed(1)} mm · ${t.used}/${t.n} markers · ${t.rms_px.toFixed(2)} px`;
}

function drawOverlay() {
  const r = gOverlay.getBoundingClientRect(); const dpr = window.devicePixelRatio || 1;
  gOverlay.width = Math.round(r.width * dpr); gOverlay.height = Math.round(r.height * dpr);
  const g = gOverlay.getContext("2d"); g.clearRect(0, 0, gOverlay.width, gOverlay.height);
  const t = TRACK; if (!t || !t.iw) return;
  const sx = gOverlay.width / t.iw, sy = gOverlay.height / t.ih, P = (p) => [p[0] * sx, p[1] * sy];
  g.lineJoin = "round"; g.lineWidth = 2 * dpr;
  const poly = (pts, close) => { let first = true; g.beginPath(); for (const p of pts) { if (!p) { first = true; continue; } const [x, y] = P(p); first ? g.moveTo(x, y) : g.lineTo(x, y); first = false; } if (close) g.closePath(); g.stroke(); };
  const dot = (p, rad, col) => { if (!p) return; const [x, y] = P(p); g.fillStyle = col; g.beginPath(); g.arc(x, y, rad * dpr, 0, 7); g.fill(); };
  const label = (p, txt, col) => { if (!p) return; const [x, y] = P(p); g.font = `${12 * dpr}px Segoe UI`; g.fillStyle = "rgba(0,0,0,.6)"; const w = g.measureText(txt).width; g.fillRect(x + 6 * dpr, y - 14 * dpr, w + 8 * dpr, 17 * dpr); g.fillStyle = col; g.fillText(txt, x + 10 * dpr, y - 1 * dpr); };
  if (LAYERS.markers) { g.strokeStyle = "rgba(60,207,122,.85)"; g.lineWidth = 1.5 * dpr; for (const m of t.markers) poly(m, true); }
  g.lineWidth = 2 * dpr;
  if (LAYERS.disc && t.ring) {
    g.strokeStyle = "rgba(220,90,255,.9)"; poly(t.ring, false);
    for (const p of t.pockets) dot(p.uv, p.k === 0 ? 6 : 4, p.k === 0 ? "#ff4d4d" : "#ffa94d");
    g.strokeStyle = "#dc5aff"; poly(t.axis, false);
    label(t.centre, `${t.theta.toFixed(1)}°  h ${t.h.toFixed(1)}`, "#f0c6ff");
  }
  if (LAYERS.keepin && t.keepin) {   // where the object must stay (front drive), and the disc centre
    g.lineWidth = 3 * dpr; g.setLineDash([10 * dpr, 7 * dpr]); g.strokeStyle = "rgba(80,220,140,.95)"; poly(t.keepin.ring, false); g.setLineDash([]);
    dot(t.centre, 5, "rgba(80,220,140,.95)"); g.lineWidth = 2 * dpr;
  }
  if (LAYERS.drives && t.drives) for (const [n, p] of Object.entries(t.drives)) { dot(p, 7, "rgba(63,167,255,.9)"); label(p, n, "#9fd2ff"); }
  if (LAYERS.toolhead && t.toolhead) { g.strokeStyle = "rgba(255,210,80,.9)"; for (const e of t.toolhead) poly(e, false); dot(t.nozzle, 4, "#ffd250"); }
  if (LAYERS.gantry && t.gantry) { g.strokeStyle = "rgba(255,140,60,.6)"; for (const e of t.gantry) poly(e, false); }
}
new ResizeObserver(drawOverlay).observe(gOverlay);

// ------------------------------------------------------------------ jobs
const LOGS = {};   // id -> {lines, n}
async function fetchLog(id) {
  const L = LOGS[id] || (LOGS[id] = { lines: [], n: 0 });
  const r = await api(`/api/jobs/${id}/log?since=${L.n}`); L.lines.push(...r.lines); L.n = r.n; return L;
}
let selJob = null;
async function renderJobs() {
  const box = $("#jobList");
  box.innerHTML = JOBS.slice().reverse().map((j) => `<div class="job ${j.id === selJob ? "sel" : ""}" data-id="${j.id}">
    <span class="st ${j.running ? "" : j.rc === 0 ? "dim" : ""}">${j.running ? (j.stop_requested ? "stopping…" : "running") : "exit " + j.rc}</span>
    <b>${esc(j.kind)}</b> ${esc(j.root)}<br><span class="dim">${esc(j.step || j.last).slice(0, 80)}</span></div>`).join("") || '<div class="dim">no jobs yet</div>';
  $$("#jobList .job").forEach((d) => d.onclick = () => { selJob = d.dataset.id; renderJobs(); });
  if (!selJob && JOBS.length) selJob = JOBS[JOBS.length - 1].id;
  const j = JOBS.find((x) => x.id === selJob); if (!j) return;
  $("#logTitle").textContent = `${j.kind} · ${j.root} · ${j.cmd}`;
  const sb = $("#stopBtn"); sb.classList.toggle("hidden", !j.running);
  sb.textContent = j.kind === "process" ? "Stop processing" : "Stop (between strokes)";
  sb.onclick = async () => { if (!await ask({ title: "Stop this job?", text: j.kind === "process" ? "" : "A scan stops before its next turn.", ok: "Stop", kind: "danger" })) return; try { toast((await post(`/api/jobs/${j.id}/stop`)).msg, 6000); } catch (e) { toast(e.message); } };
  const L = await fetchLog(j.id); const pre = $("#jobLog"); const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  pre.textContent = L.lines.slice(-3000).join("\n"); if (atEnd) pre.scrollTop = pre.scrollHeight;
}

// ------------------------------------------------------------------ scans
// empty slots (2026-11-23 user: "recent scans here with nothing should show empty slots still. same for my scans page"):
// dashed placeholders fill the grid up to whole rows (at least minRows); the first one says what goes there when empty
function padGrid(el, minRows, slot, emptyText) {
  el.querySelectorAll(".empty").forEach((e) => e.remove());
  const cols = Math.max(1, getComputedStyle(el).gridTemplateColumns.split(" ").filter(Boolean).length);
  const n = el.children.length, total = Math.max(minRows * cols, Math.ceil(n / cols) * cols);
  let h = ""; for (let i = n; i < total; i++) h += slot(i === 0 && !n ? emptyText : "");
  el.insertAdjacentHTML("beforeend", h);
}
const scanSlot = (t) => `<div class="scan-card empty"><div class="thumb">${t ? `<span>${esc(t)}</span>` : ""}</div><div class="meta"><b>&nbsp;</b><span class="dim">&nbsp;<br>&nbsp;</span></div></div>`;
const recentSlot = (t) => `<div class="rcard empty"><div class="thumb">${t ? `<span>${esc(t)}</span>` : ""}</div></div>`;
const padScans = () => padGrid($("#scanList"), 2, scanSlot, "No scans yet: start one in the Scan tab");
const padRecent = () => padGrid($("#recent"), 1, recentSlot, "Your scans show here");
window.addEventListener("resize", () => { if (!$("#scanList").classList.contains("hidden")) padScans(); padRecent(); });
async function loadScans() {
  $("#scanDetail").classList.add("hidden"); $("#scanList").classList.remove("hidden");
  const list = await api("/api/scans");
  const thumb = (s) => !s.thumb ? "" : `/api/thumb/${encodeURIComponent(s.name)}?v=${Math.round(s.mtime)}`;
  $("#scanList").innerHTML = list.map((s) => `<div class="scan-card" data-name="${esc(s.name)}">
    <div class="thumb" style="background-image:url('${thumb(s)}')"></div>
    <div class="meta"><span class="state ${s.mesh ? "ready" : /…/.test(s.state) ? "busy" : ""}">${s.mesh ? "model ready" : esc(s.state)}</span><b>${esc(s.name)}</b><span class="dim">${s.detail ? s.detail + " · " : ""}${s.stations} views<br>${new Date((s.created || s.mtime) * 1000).toLocaleString()}</span></div></div>`).join("");
  padScans();
  $$(".scan-card:not(.empty)").forEach((c) => c.onclick = () => openScan(c.dataset.name));
}
$("#backBtn").onclick = loadScans;
$("#impBtn").onclick = () => $("#impFile").click();
$("#impFile").onchange = async (e) => {
  const f = e.target.files[0]; e.target.value = ""; if (!f) return;
  const fd = new FormData(); fd.append("file", f); toast("importing " + f.name + "…", 60000);
  try {
    const r = await fetch("/api/scans/import", { method: "POST", body: fd }); const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || r.statusText);
    toast("imported as " + j.name); await loadScans(); openScan(j.name);
  } catch (err) { toast("not imported: " + err.message, 8000); }
};
$("#expBtn").onclick = async () => {
  if (!CUR) return;
  if (!await ask({ title: `Export ${CUR.name}?`, text: "Packs the scan into a .zip (several hundred MB) to build it on a PC with an NVIDIA graphics card (or an AMD one on Linux): there, My scans > Import scan.", ok: "Export" })) return;
  try {
    const j = await post(`/api/scans/${encodeURIComponent(CUR.name)}/export`); toast("exporting… (Jobs shows the progress)", 6000);
    const wait = setInterval(async () => {
      const jj = (JOBS || []).find((x) => x.id === j.id); if (!jj || jj.running) return;
      clearInterval(wait);
      if (jj.rc === 0) { toast("exported: " + j.out, 8000); post("/api/open_exports").catch(() => {}); } else toast("export failed: see Jobs", 8000);
    }, 1500);
  } catch (err) { toast("not exported: " + err.message, 7000); }
};
let CUR = null;
async function showPalette(name) {   // the colour 3MF's filaments as swatches next to its button
  const p = await api(`/api/palette/${encodeURIComponent(name)}`).catch(() => null);
  if (CUR?.name !== name) return false;
  $("#palSw").innerHTML = (p || []).map((f) => `<span style="background:${f.colour}" title="Filament ${f.filament}: ${f.colour} (${Math.round(100 * f.share)}%)"></span>`).join("");
  $$(".nCol").forEach((s) => s.textContent = p ? `${p.length} color${p.length > 1 ? "s" : ""}` : "colors");
  return !!p;
}
async function openInOrca(name, btn, k = 4) {   // the backend opens snapmaker-orca://open?file=<this app's .3mf URL>
  const old = btn.innerHTML; btn.disabled = true; btn.textContent = "Opening…";
  try { await post(`/api/open_orca/${encodeURIComponent(name)}?colours=${k}`); toast("Opening in Snapmaker Orca"); }
  catch (e) { toast(e.message, 6000); }
  finally { btn.disabled = false; btn.innerHTML = old; if (CUR?.name === name) showPalette(name); }
}
document.addEventListener("click", (e) => {   // the Files menu: opens on its button, closes on a pick or any other click
  const m = $("#filesMenu"); if (!m) return;
  if (e.target.closest("#filesBtn")) { m.classList.toggle("hidden"); return; }
  if (!e.target.closest("#filesMenu") || e.target.closest(".ddopt")) m.classList.add("hidden");
});
async function openScan(name) {
  const d = await api(`/api/scans/${encodeURIComponent(name)}`); CUR = d;
  $("#scanList").classList.add("hidden"); $("#scanDetail").classList.remove("hidden");
  $("#dName").textContent = d.name;
  $("#procDetail").value = d.plan?.detail || d.process?.detail || "standard";   // process at the detail the scan was captured with
  const hasMesh = d.recons.some((r) => r.meshes.some((m) => m.includes("clean")));
  $("#dlBtns").classList.toggle("hidden", !hasMesh);
  $$("#dlBtns a").forEach((a) => a.href = `/api/export/${encodeURIComponent(d.name)}?fmt=${a.dataset.fmt}${a.dataset.k ? `&colours=${a.dataset.k}` : ""}`);
  $("#filesMenu").classList.add("hidden");
  $("#orcaBtn").onclick = () => openInOrca(d.name, $("#orcaBtn"), 4);
  $("#orca1Btn").onclick = () => openInOrca(d.name, $("#orca1Btn"), 1);
  $$(".nCol").forEach((s) => s.textContent = "colors"); $("#palSw").innerHTML = "";
  if (hasMesh) (async () => {   // the colour count at once (made ahead by the server), else polled while it is made (~15 s)
    if (await showPalette(d.name)) return;
    let n = 0; const t = setInterval(async () => { if (++n > 90 || CUR?.name !== d.name || await showPalette(d.name)) clearInterval(t); }, 2000);
  })();
  $("#procBtn").textContent = hasMesh ? "Build again" : "Build the 3-D model";
  const ext = d.recons.filter((r) => r.extent).slice(-1)[0]?.extent;
  $("#dMeta").textContent = `${d.stations.length} views${d.plan?.detail ? ` · ${d.plan.detail}` : ""}${ext ? ` · ${ext.map((v) => (v / 10).toFixed(1)).join(" × ")} cm` : ""}`;
  $("#dMeta").title = `${d.strokes ? `${d.strokes} strokes · ` : ""}${d.plan ? `Z ${d.plan.z?.join(" → ")}` : ""}`;
  const F = (p) => `/api/file/${encodeURIComponent(d.name)}/${p}`;
  // 2026-11-22 user: "remove this technical details checkbox, just show the info by default, in a compact way so layout
  // stays the same": views (angle, frames, the movement check's shift), versions, frames, images in About this scan
  $("#reconTbl").innerHTML = '<tr><th>output</th><th class="num">PSNR</th><th class="num">size mm</th></tr>' + d.recons.map((r) =>
    `<tr><td>${esc(r.dir)}</td><td class="num">${r.psnr ?? "–"}</td><td class="num">${r.extent ? r.extent.map((v) => v.toFixed(0)).join(" × ") : "–"}</td></tr>`).join("");
  const mvp = d.process && d.process.passes && d.process.passes.length ? d.process.passes[d.process.passes.length - 1] : null;
  const mvs = {}; if (mvp) for (const s of mvp.stations) mvs["s" + s.station] = s;
  $("#stTbl").innerHTML = `<tr><th>view</th><th class="num">angle</th><th class="num">frames</th>${mvp ? '<th class="num" title="shift found by the movement check">shift</th>' : ""}</tr>` + d.stations.map((s) => {
    const m = mvs[s.name];
    return `<tr class="${m && m.moved ? "moved" : ""}" title="${esc(s.chain_note || "table")}"><td>${s.name}</td><td class="num">${s.theta != null ? s.theta.toFixed(1) + "°" : "–"}</td><td class="num">${s.frames}</td>`
      + (mvp ? `<td class="num">${m ? `${m.deg}° ${m.mm} mm` : "–"}</td>` : "") + "</tr>";
  }).join("");
  // frames
  $("#frSt").innerHTML = d.stations.filter((s) => s.frames).map((s) => `<option value="${s.name}" data-n="${s.frames}">${s.name}</option>`).join("");
  const setFrame = async () => {
    const st = $("#frSt").value; if (!st) return; const k = +$("#frK").value;
    const r = await fetch(`/api/frame/${encodeURIComponent(d.name)}/${st}/${k}`); $("#frZ").textContent = `Z ${r.headers.get("X-Z")}`;
    $("#frImg").src = URL.createObjectURL(await r.blob());
  };
  $("#frSt").onchange = () => { const n = +$("#frSt").selectedOptions[0].dataset.n; $("#frK").max = n - 1; $("#frK").value = Math.floor(n / 2); setFrame(); };
  $("#frK").oninput = setFrame; if (d.stations.length) $("#frSt").onchange();
  // images
  const imgs = d.images.map((f) => ({ src: F(f), name: f })).concat(d.recons.flatMap((r) => r.images.map((f) => ({ src: F(r.dir + "/" + f), name: r.dir + "/" + f }))));
  $("#imgGrid").innerHTML = imgs.map((i) => `<a href="${i.src}" data-lb="${esc(i.name)}" title="${esc(i.name)}"><img loading="lazy" src="${i.src}">${esc(i.name)}</a>`).join("");
  // meshes: every version's trimmed mesh first, then its other meshes (raw) by name
  const meshes = d.recons.flatMap((r) => r.meshes.sort((a, b) => (b.includes("clean") - a.includes("clean")))
    .map((m, i) => ({ r: r.dir, m, label: r.label + (i ? ` · ${m.replace(/\.ply$/, "")}` : "") + (r.psnr ? ` · ${r.psnr} dB` : "") })));
  const opts = meshes.map((x) => `<option value="${x.r}/${x.m}">${esc(x.label)}</option>`).join("");
  $("#meshSel").innerHTML = opts || "<option>no model yet</option>";
  $("#meshSel").onchange = () => { const [r, m] = $("#meshSel").value.split("/"); if (m) loadMesh(d.name, r, m, 0); };
  if (viewer) { LOAD_SEQ[1]++; clearSlot(1); }
  const best = meshes[0];
  if (best) { $("#meshSel").value = `${best.r}/${best.m}`; loadMesh(d.name, best.r, best.m, 0); }
  else if (viewer) { LOAD_SEQ[0]++; clearSlot(0); $("#viewerMsg").classList.add("hidden"); $("#meshInfo").textContent = ""; }   // no model: an empty viewer, not the last scan's
  // notes, short (2026-11-20 user: concise); the longer advice is the hover tip
  const N = [];
  const cur = d.recons.find((r) => r.current);
  if (cur) N.push(["ok", "&#10003;", `Model ready${d.minutes ? ` · ${Math.round(d.minutes)} min build` : ""}${d.process?.detail ? ` · ${esc(d.process.detail)}` : ""}`]);
  else if (d.recons.length) N.push(["warn", "!", "Last build did not finish", "Earlier versions are in the model menu."]);
  else N.push(["info", "i", "Not built yet"]);
  if (d.movement) N.push([d.movement.level, d.movement.level === "ok" ? "&#10003;" : "!", esc(d.movement.text), d.movement.tip]);
  const cw = d.warnings.filter((w) => w.kind === "clearance");
  if (cw.length) N.push(["warn", "!", `Toolhead path not clear at ${cw.length} turn${cw.length > 1 ? "s" : ""}${cw[0].image ? ` · <a href="${F(cw[0].image)}" data-lb="Toolhead path check">picture</a>` : ""}`, cw[0].text]);
  const nPrev = d.recons.filter((r) => r.earlier).length;
  if (nPrev) N.push(["info", "i", `${nPrev} earlier version${nPrev > 1 ? "s" : ""} · in the model menu`]);
  $("#notes").innerHTML = N.map(([c, ic, t, tip]) => `<div class="note ${c}" title="${esc(tip || "")}"><span class="ic">${ic}</span><span>${t}</span></div>`).join("");
}
$("#openBtn").onclick = async () => { if (!CUR) return; const b = $("#openBtn"); b.disabled = true; const t = setTimeout(() => toast("preparing the model files…", 15000), 600);
  try { toast((await post(`/api/open/${encodeURIComponent(CUR.name)}`)).msg); } catch (e) { toast(e.message); } clearTimeout(t); b.disabled = false; };
const PROC_TIME = { quick: "about 7 min", standard: "about 12 min", fine: "about 20 min" };   // one pass (TURNTABLE.md "Plush flaps", 2026-11-20)
$("#procBtn").onclick = async () => {
  if (!CUR) return;
  if (GPU && GPU.checked && !GPU.ok) { await ask({ title: "No model building on this PC", text: `${GPU.why[0].toUpperCase() + GPU.why.slice(1)}. Export the scan and build it on a PC with an NVIDIA graphics card, or an AMD one on Linux (there: My scans > Import scan).`, ok: "OK", cancel: null, kind: "warn" }); return; }
  const det = $("#procDetail").value;
  const had = CUR.recons.some((r) => r.current);
  if (!await ask({ title: `Build the 3-D model of ${CUR.name}?`, text: `${det[0].toUpperCase() + det.slice(1)} detail, ${PROC_TIME[det]} on the GPU.${had ? " The current model is kept for comparison." : ""}`, ok: "Build" })) return;
  try { const j = await post("/api/jobs", { kind: "process", name: CUR.name, options: { detail: det } }); toast("building the 3-D model" + (j.kept?.length ? " (previous model kept)" : "")); showView("scan"); }
  catch (e) { toast("not started: " + e.message, 6000); }
};

// ------------------------------------------------------------------ 3-D viewer
let viewer = null;
function makeViewer() {
  const el = $("#viewer3d"); const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(window.devicePixelRatio); el.appendChild(renderer.domElement);
  renderer.toneMapping = THREE.ACESFilmicToneMapping; renderer.toneMappingExposure = 1.0;   // shaded only: the unlit colour material has toneMapped false
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0x100e0c);
  const camera = new THREE.PerspectiveCamera(35, 1, 1, 5000); camera.up.set(0, 0, 1);
  const hemi = new THREE.HemisphereLight(0xffffff, 0x404040, 1.6); scene.add(hemi);
  const sun = new THREE.DirectionalLight(0xffffff, 1.6); sun.position.set(200, -300, 400); scene.add(sun);
  const grid = new THREE.GridHelper(300, 30, 0x3a332b, 0x25211c); grid.rotation.x = Math.PI / 2; scene.add(grid);
  // shaded = lit by a studio HDRI (2026-11-22, user: "shaded should apply a proper hdri instead to show natural shading"):
  // Poly Haven brown_photostudio_02 (CC0, 1k; chosen over studio_small_09/03 and photo_studio_loft_hall: those lit flat or washed out) prefiltered once; the equirect sits on a sphere turned to Z-up first (r160
  // has no environmentRotation). The dark background stays. Until it loads, the old hemisphere + sun light it.
  new RGBELoader().load("/static/vendor/brown_photostudio_02_1k.hdr", (hdr) => {
    const es = new THREE.Scene(), sph = new THREE.Mesh(new THREE.SphereGeometry(100, 64, 32), new THREE.MeshBasicMaterial({ map: hdr, side: THREE.BackSide }));
    sph.rotation.x = Math.PI / 2; const turn = new THREE.Group(); turn.rotation.z = Math.PI; turn.add(sph); es.add(turn);   // Z-up, then turned 180 deg so the key light faces the front (2026-11-22 user)
    const pm = new THREE.PMREMGenerator(renderer); v.env = pm.fromScene(es, 0, 0.1, 1000).texture;
    sph.geometry.dispose(); sph.material.dispose(); hdr.dispose(); pm.dispose(); v.applyLight();
  });
  const controls = new OrbitControls(camera, renderer.domElement); controls.enableDamping = true;
  const v = { renderer, scene, camera, controls, mesh: null, slots: [null, null], names: ["", ""], grid, env: null,
    applyLight() {   // HDRI for shaded meshes once loaded; the direct lights only as the fallback
      const on = !!this.env; scene.environment = this.env; hemi.intensity = on ? 0 : 1.6; sun.intensity = on ? 0 : 1.6; this.dirty = true; },
    dirty: true,
    resize() { const r = el.getBoundingClientRect(); if (!r.width) return; renderer.setSize(r.width, r.height); camera.aspect = r.width / r.height; camera.updateProjectionMatrix(); this.dirty = true; } };
  new ResizeObserver(() => v.resize()).observe(el); v.resize();
  // 2026-11-22 (user: the viewport freezes at times): it rendered every frame, hidden or not, competing with processing
  // for the GPU. Now a frame only when the camera moved (damping included), the model/material/light changed or the size
  // changed, and nothing while the viewer is hidden (another view, or the scan list).
  controls.addEventListener("change", () => { v.dirty = true; });
  (function loop() {
    requestAnimationFrame(loop);
    if (el.offsetParent === null) return;
    if (controls.update()) v.dirty = true;
    if (v.dirty) { v.dirty = false; renderer.render(scene, camera); }
  })();
  return v;
}
function clearSlot(i) {
  const m = viewer.slots[i]; if (m) { viewer.scene.remove(m); m.geometry.dispose(); m.material.dispose(); }
  viewer.slots[i] = null; viewer.names[i] = ""; viewer.mesh = viewer.slots[0]; viewer.dirty = true;
}
function frameViewer() {   // slot 1 (comparison) stands to the right of slot 0, same height; the camera sees both
  const [a, b] = viewer.slots; if (!a) return;
  a.geometry.computeBoundingBox(); const A = a.geometry.boundingBox.clone();
  if (b) {
    b.geometry.computeBoundingBox(); const B = b.geometry.boundingBox;
    b.position.set(A.max.x - B.min.x + 0.15 * (A.max.x - A.min.x), (A.min.y + A.max.y) / 2 - (B.min.y + B.max.y) / 2, A.min.z - B.min.z);
    A.union(B.clone().translate(b.position));
  }
  const c = A.getCenter(new THREE.Vector3()), size = A.getSize(new THREE.Vector3());
  viewer.grid.position.set(c.x, c.y, A.min.z);
  const d = Math.max(size.x, size.y, size.z) * (b ? 1.6 : 2.2); viewer.camera.position.set(c.x + d * .25, c.y - d * .95, c.z + d * .4);
  viewer.dirty = true; viewer.controls.target.copy(c); viewer.camera.near = d / 100; viewer.camera.far = d * 20; viewer.camera.updateProjectionMatrix();
  const info = (m) => `${(m.geometry.index ? m.geometry.index.count / 3 : m.geometry.attributes.position.count / 3).toLocaleString()} faces`;
  const S = a.geometry.boundingBox.getSize(new THREE.Vector3());
  $("#meshInfo").textContent = b ? `left: ${viewer.names[0]} · right: ${viewer.names[1]}` : `${info(a)} · ${S.x.toFixed(0)} × ${S.y.toFixed(0)} × ${S.z.toFixed(0)} mm`;
}
const LOAD_SEQ = [0, 0];
async function loadMesh(scan, recon, mesh, slot = 0) {
  viewer = viewer || makeViewer(); const msg = $("#viewerMsg"); const seq = ++LOAD_SEQ[slot];
  if (!mesh) { clearSlot(slot); frameViewer(); return; }
  msg.classList.remove("hidden"); msg.textContent = "loading the model…";
  const slow = setTimeout(() => { msg.textContent = "preparing a light copy of the model for viewing (first time only, ~10-40 s)…"; }, 1500);
  try {
    const geo = await meshGeometry(`/api/mesh/${encodeURIComponent(scan)}/${recon}/${mesh}`);
    if (seq !== LOAD_SEQ[slot]) { geo.dispose(); return; }   // a newer choice came in meanwhile
    const hasCol = !!geo.attributes.color;
    clearSlot(slot);
    viewer.slots[slot] = new THREE.Mesh(geo, meshMat(hasCol)); viewer.scene.add(viewer.slots[slot]); viewer.mesh = viewer.slots[0];
    const sel = $("#meshSel"); viewer.names[slot] = (sel.selectedOptions[0]?.textContent || recon).split(" · ").slice(0, 2).join(" ");
    frameViewer(); msg.classList.add("hidden");
  } catch (e) { msg.textContent = "model: " + e.message; }
  finally { clearTimeout(slow); }
}
// download + parse + normals in a worker (mesh_worker.js); the page only wraps the arrays. No worker (or it failed to
// start): the old main-thread parse.
let meshWorker = null, meshWorkerOk = true, meshJobN = 0; const meshJobs = new Map();
async function meshGeometry(url) {
  if (meshWorkerOk) {
    try {
      if (!meshWorker) {
        meshWorker = new Worker("/static/mesh_worker.js", { type: "module" });
        meshWorker.onmessage = (e) => { const j = meshJobs.get(e.data.id); if (!j) return; meshJobs.delete(e.data.id); e.data.error ? j.reject(new Error(e.data.error)) : j.resolve(e.data); };
        meshWorker.onerror = (e) => { e.preventDefault(); meshWorkerOk = false; meshWorker = null; for (const j of meshJobs.values()) j.reject(Object.assign(new Error("worker"), { worker: true })); meshJobs.clear(); };
      }
      const d = await new Promise((resolve, reject) => { const id = ++meshJobN; meshJobs.set(id, { resolve, reject }); meshWorker.postMessage({ id, url }); });
      const geo = new THREE.BufferGeometry();
      for (const [k, [arr, size, norm]] of Object.entries(d.attrs)) geo.setAttribute(k, new THREE.BufferAttribute(arr, size, norm));
      if (d.index) geo.setIndex(new THREE.BufferAttribute(d.index, 1));
      return geo;
    } catch (e) { if (!e.worker) throw e; }
  }
  const geo = new PLYLoader().parse(await (await api(url)).arrayBuffer()); geo.computeVertexNormals(); return geo;
}
function meshMat(hasCol) {
  return $("#shade").checked || !hasCol ? new THREE.MeshStandardMaterial({ vertexColors: hasCol, roughness: 1, metalness: 0, envMapIntensity: 1, color: hasCol ? 0xffffff : 0xb8c0cc })
                                        : new THREE.MeshBasicMaterial({ vertexColors: true, toneMapped: false });
}
$("#shade").onchange = () => {   // new material on the same mesh: the camera stays where it is
  if (!viewer) return;
  for (const m of viewer.slots) if (m) { m.material.dispose(); m.material = meshMat(!!m.geometry.attributes.color); }
  viewer.dirty = true;
};
// the turntable install video (rendered from the bed scan + kit models: tools/install_video/), Setup's right side
// the right side shows the chosen step (click a reached step on the left), else the current one
let KIT_PANE = null, KIT_AUTO = null;
const PANES = { printer: ["#kPrnCard", "#kPrnPane", null], print: ["#kFilCard", "#kPrintCard", null], install: ["#kInstCard", "#kVidCard", "#kVid"], cam: ["#kCamCard", "#kCamPane", null], bg: ["#kBgCard", "#kBgVidCard", "#kBgVid"] };
// step 4 camera (2026-11-30): calibrated on this printer, or skipped (the bundled model from another printer)
const camDone = (S) => !!(CAM && CAM.using === "printer") || !!S.cam_skipped;
const camRunning = () => !!(CAM && CAM.job && CAM.job.running);
function kitPane(allPrinted, S) {
  const auto = !prnOk() ? "printer" : !allPrinted ? "print" : !(S.done || S.skipped) ? "install" : !camDone(S) ? "cam" : "bg";
  if (auto !== KIT_AUTO) { KIT_AUTO = auto; KIT_PANE = null; }   // a step finished: follow it
  const order = Object.keys(PANES); stepScroll("setup", view === "setup" ? order.indexOf(auto) : -1, order.map((k) => $(PANES[k][0])));
  const pane = KIT_PANE || auto;
  for (const [k, [side, card, vid]] of Object.entries(PANES)) {
    $(side).classList.toggle("shown", k === pane); $(card).classList.toggle("hidden", k !== pane);
    if (vid) { const v = $(vid); if (k === pane && view === "setup" && !(k === "bg" && bgRecording())) { if (v.paused) v.play().catch(() => {}); } else if (!v.paused) v.pause(); }
  }
  // recording the background: the printer's live camera instead of the example video (2026-11-22 user)
  const live = pane === "bg" && bgRecording() && view === "setup";
  $("#kBgVid").classList.toggle("hidden", live); $("#kBgLive").classList.toggle("hidden", !live);
  $("#kBgVidSub").textContent = live ? "Live camera: keep the disc empty and the door shut." : "The empty disc, filmed at every angle and height. Once, about 20 min.";
  // the camera step (2026-11-30, user: "show live camera, with estimated overlay position first, then the correct
  // position once done"): the live camera with the overlay drawn through the camera model in use
  const camLive = pane === "cam" && view === "setup";
  $("#kCamSub").textContent = camRunning() ? "Calibrating: keep the disc empty and the door shut." : "Turntable on, disc empty, door shut. About 7 min.";
  LIVE_IMG = live ? "#kBgLive" : null;
  if (live && !bgLiveOn) { bgLiveOn = true; bgLiveLoop(); } else if (!live) bgLiveOn = false;
  if (camLive && !camLiveOn) { camLiveOn = true; camLiveLoop(); } else if (!camLive) camLiveOn = false;
  if (camLive) camFit();
}
// ---- camera step live view: snapshot -> /api/track (the server draws nothing: it returns the overlay geometry,
// projected through the camera model it uses now) -> canvas. The tag says which model that is.
let camLiveOn = false, CAMTRACK = null;
async function camLiveLoop() {
  const img = $("#kCamLive"), msg = $("#kCamMsg");
  while (camLiveOn) {
    const t0 = performance.now();
    try {
      const r = await fetch("/api/snapshot?t=" + Date.now()); if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
      const blob = await r.blob(), url = URL.createObjectURL(blob);
      await new Promise((ok) => { img.onload = img.onerror = ok; img.src = url; });
      if (img._url) URL.revokeObjectURL(img._url); img._url = url; msg.classList.add("hidden");
      const t = await (await fetch("/api/track", { method: "POST", body: blob })).json();
      if (!t.busy) { CAMTRACK = t; camOverlay(); }
    } catch (e) { msg.textContent = prnOk() ? "No camera picture: " + e.message : "Connect the printer (step 1) to see its camera."; msg.classList.remove("hidden"); }
    await new Promise((ok) => setTimeout(ok, Math.max(0, 900 - (performance.now() - t0))));
  }
}
function camFit() {   // the 16:9 picture as large as the pane allows, the overlay canvas on top of it
  const w = $("#kCamLiveWrap"), st = $("#kCamStage"), W = w.clientWidth, H = w.clientHeight; if (!W || !H) return;
  const sw = Math.min(W, H * 16 / 9); st.style.width = `${Math.floor(sw)}px`; st.style.height = `${Math.floor(sw * 9 / 16)}px`; camOverlay();
}
new ResizeObserver(() => { if (camLiveOn) camFit(); }).observe($("#kCamLiveWrap"));
function camOverlay() {
  const cv = $("#kCamOvl"), r = cv.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(r.width * dpr); cv.height = Math.round(r.height * dpr);
  const g = cv.getContext("2d"); g.clearRect(0, 0, cv.width, cv.height);
  const tag = $("#kCamTag"), c = CAM || {}, run = camRunning(), mine = c.using === "printer";
  const date = c.info && c.info.t ? new Date(c.info.t * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "";
  tag.className = "camtag " + (run ? "run" : mine ? "cal" : "est");
  tag.textContent = run ? "Calibrating · overlay still from the current model" : mine ? `Calibrated on this printer${date ? " · " + date : ""}` : "Estimated · camera model from another printer";
  const t = CAMTRACK; if (!t || !t.iw) return;
  const sx = cv.width / t.iw, sy = cv.height / t.ih, P = (p) => [p[0] * sx, p[1] * sy];
  const poly = (pts) => { let f = true; g.beginPath(); for (const p of pts || []) { if (!p) { f = true; continue; } const [x, y] = P(p); f ? g.moveTo(x, y) : g.lineTo(x, y); f = false; } g.stroke(); };
  const dot = (p, rad, col) => { if (!p) return; const [x, y] = P(p); g.fillStyle = col; g.beginPath(); g.arc(x, y, rad * dpr, 0, 7); g.fill(); };
  g.lineJoin = "round";
  if (t.expect) {
    g.lineWidth = 2.5 * dpr; g.strokeStyle = "rgba(220,90,255,.95)"; poly(t.expect.ring);
    dot(t.expect.centre, 5, "rgba(220,90,255,.95)");
    for (const p of t.expect.pockets || []) dot(p, 4.5, "#ffa94d");
  }
  if (t.toolhead) { g.lineWidth = 2 * dpr; g.strokeStyle = "rgba(255,210,80,.9)"; for (const e of t.toolhead) poly(e); dot(t.nozzle, 5, "#ffd250"); }
}
const bgRecording = () => !!(BG && BG.job && BG.job.running);
let bgLiveOn = false, LIVE_IMG = null;
async function bgLiveLoop() {   // snapshots, one after the other (~1-2 per second), while the live view is shown
  while (bgLiveOn) {
    const img = $(LIVE_IMG || "#kBgLive");
    const t0 = performance.now();
    await new Promise((ok) => { img.onload = img.onerror = ok; img.src = "/api/snapshot?t=" + Date.now(); });
    await new Promise((ok) => setTimeout(ok, Math.max(0, 700 - (performance.now() - t0))));
  }
}
for (const [k, [side]] of Object.entries(PANES)) $(side).addEventListener("click", () => {
  if ($(side).classList.contains("muted") || KIT_PANE === k) return;
  KIT_PANE = k; renderKit();
});
// pictures open in the app (2026-11-22 user: "clicking image here opens in browser, it should open in app as a pop up")
function lightbox(src, cap) { $("#lbImg").src = src; $("#lbCap").textContent = cap || ""; $("#lbDlg").showModal(); }
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-lb]"); if (!a) return;
  e.preventDefault(); lightbox(a.href, a.dataset.lb);
});
$("#lbDlg").onclick = (e) => { if (e.target.id !== "lbCap") $("#lbDlg").close(); };
$("#frImg").onclick = () => { if ($("#frImg").src) lightbox($("#frImg").src, `${$("#frSt").value} · ${$("#frZ").textContent}`); };

// ------------------------------------------------------------------ guided scan: checks -> place -> detail -> start;
// then one progress card for scan -> (empty-disc pass) -> build -> result. 2026-11-20 (user): concise state labels,
// override checks (warned, confirmed), Custom detail with the real scan and build settings, Camera & tools merged in.
const DETAILS = {   // minutes (capture for a tall object; build = one pass, TURNTABLE.md 2026-11-20)
  quick:    { label: "Quick",    tip: "Shape and colors; small details softer.", scan: 15, proc: 7 },
  standard: { label: "Standard", tip: "Extra exposures for shiny and dark parts. Good for most objects.", scan: 18, proc: 12 },
  fine:     { label: "Fine",     tip: "Twice the photos and the longest build. The most detail.", scan: 22, proc: 20 },
  custom:   { label: "Custom",   tip: "Set the scan and build settings yourself." },
};
// the presets behind Quick / Standard / Fine (tt_scan.py CAPTURE + process_scan.py DETAIL): Custom's placeholders
const PRESET = {
  quick:    { stations: 12, per: 2, z_step: 40, brackets: "none", drive: "front", local_rec: true, voxel: 1.0, iters: 2500, res: 0.5, budget: 20, passes: 1 },
  standard: { stations: 12, per: 2, z_step: 20, brackets: "0.35,0.14", drive: "front", local_rec: true, voxel: 0.8, iters: 5000, res: 0.35, budget: 40, passes: 1 },
  fine:     { stations: 12, per: 2, z_step: 10, brackets: "0.35,0.14", drive: "front", local_rec: true, voxel: 0.6, iters: 6000, res: 0.25, budget: 150, passes: 1 },
};
let gDet = QS.get("detail") || store.get("detail", "standard"); if (!DETAILS[gDet]) gDet = "standard";
let CUSTOM = Object.assign({ base: "standard" }, store.get("custom", {}));
function renderChoices() {
  $("#gDetail").innerHTML = Object.entries(DETAILS).map(([k, d]) => `<label class="choice ${k === gDet ? "sel" : ""}" data-k="${k}" title="${esc(d.tip)}">
    <input type="radio" name="gdet" value="${k}" ${k === gDet ? "checked" : ""}><b>${d.label}</b>
    <span class="tm">${d.scan ? `~${d.scan} + ${d.proc} min` : "your settings"}</span></label>`).join("");
  $$("#gDetail .choice").forEach((c) => c.onclick = (e) => { e.preventDefault(); gDet = c.dataset.k; store.set("detail", gDet); renderChoices(); renderCustom(); renderGuide(); });
}
function renderCustom() {
  $("#gCustom").classList.toggle("hidden", gDet !== "custom");
  const base = PRESET[CUSTOM.base] || PRESET.standard; $("#cBase").value = CUSTOM.base;
  $$("#gCustom [data-c]").forEach((el) => {
    const k = el.dataset.c, v = CUSTOM[k], b = base[k];
    if (el.type === "checkbox") el.checked = v ?? b ?? true;
    else if (el.tagName === "SELECT") el.value = v ?? b ?? el.options[0].value;
    else { el.value = v ?? ""; if (!["z_top", "z_end", "trust_r"].includes(k)) el.placeholder = String(b ?? ""); }
  });
}
$("#cBase").onchange = (e) => { CUSTOM.base = e.target.value; store.set("custom", CUSTOM); renderCustom(); };
$$("#gCustom [data-c]").forEach((el) => el.oninput = el.onchange = () => {
  const k = el.dataset.c; CUSTOM[k] = el.type === "checkbox" ? el.checked : el.value === "" ? undefined : el.value; store.set("custom", CUSTOM);
});
$("#cReset").onclick = () => { CUSTOM = { base: CUSTOM.base }; store.set("custom", CUSTOM); renderCustom(); };
function customOptions() {   // only the fields that differ from empty go to the server (empty = the preset's value)
  const base = PRESET[CUSTOM.base] || PRESET.standard, v = (k) => CUSTOM[k] ?? base[k];
  const o = { detail: CUSTOM.base, drive: v("drive"), local_rec: v("local_rec") !== false };
  for (const k of ["stations", "per", "z_step", "z_top", "z_end", "trust_r"]) if (CUSTOM[k] !== undefined) o[k] = CUSTOM[k];
  if (CUSTOM.brackets !== undefined) o.brackets = CUSTOM.brackets;
  const p = { detail: CUSTOM.base };
  for (const k of ["voxel", "iters", "res", "passes"]) if (CUSTOM[k] !== undefined) p[k] = CUSTOM[k];
  if (CUSTOM.budget !== undefined) p.budget = +CUSTOM.budget * 1e6;
  o.process = p; return o;
}
$("#refBtn").onclick = async () => {
  const name = $("#gName").value.trim();
  if (!/^[A-Za-z0-9_\-]{1,60}$/.test(name)) return toast("enter the scan name first");
  if (!await ask({ title: "Empty-disc reference pass?", text: `For "${name}". Take the object off the disc first. The printer will move.`, ok: "Start", kind: "warn" })) return;
  try { const j = await post("/api/jobs", { kind: "reference", name }); toast(`reference pass started (${j.id})`); guideTick(); } catch (err) { toast("not started: " + err.message, 6000); }
};
renderChoices(); renderCustom();
const pad = (n) => String(n).padStart(2, "0");
function defaultName() { const d = new Date(); return `scan_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}`; }
$("#gName").value = defaultName();
$("#gPlaced").onchange = () => renderGuide();
$("#gPlacedGo").onclick = () => { $("#gPlaced").checked = true; renderGuide(); };
$("#gPlacedUndo").onclick = () => { $("#gPlaced").checked = false; renderGuide(); };
$("#gName").oninput = () => renderGuide();
$("#gAuto").onchange = () => renderGuide();
let GPU = null;
(async function gpuTick() {   // checked once by the backend at start (~10 s: imports torch)
  try { GPU = await api("/api/gpu"); } catch {}
  if (!GPU || !GPU.checked) { setTimeout(gpuTick, 3000); return; }
  if (!GPU.ok) {
    $("#gAuto").checked = false; $("#gAuto").disabled = true;
    $("#gAutoHint").textContent = `No model building on this PC: ${GPU.why}. Scan here, then Export the scan (My scans) and build it on a PC with an NVIDIA graphics card (or an AMD one on Linux).`;
    $("#gAutoHint").classList.remove("hidden"); $("#procBtn").title = "needs an NVIDIA graphics card (or an AMD one on Linux) on this PC"; renderGuide();
    $("#procBtn").classList.remove("primary"); $("#expBtn").classList.add("primary");   // here: export is the way to a model
  }
})();
$("#gOverride").onchange = async (e) => {
  if (e.target.checked && !await ask({ title: "Override the checks?", text: "The scan can start with failed checks. Make sure the disc and the object are in place. It never starts while the printer prints.",
    ok: "Override", kind: "warn" })) e.target.checked = false;
  renderGuide();
};

// recent scans under the camera (fills the space a 16:9 camera leaves in a tall window)
async function loadRecent() {
  try {
    const list = (await api("/api/scans")).slice(0, 8);
    const thumb = (s) => !s.thumb ? "" : `/api/thumb/${encodeURIComponent(s.name)}?v=${Math.round(s.mtime)}`;
    $("#recent").innerHTML = list.map((s) => `<div class="rcard" data-name="${esc(s.name)}" title="${esc(s.name)}"><div class="thumb" style="background-image:url('${thumb(s)}')"></div>
      <div class="rmeta"><b>${esc(s.name)}</b><span class="${s.mesh ? "ok" : "dim"}">${s.mesh ? "model ready" : esc(s.state)}</span></div></div>`).join("");
    padRecent();
    $$("#recent .rcard:not(.empty)").forEach((c) => c.onclick = () => { showView("scans"); openScan(c.dataset.name); });
  } catch {}
}
$("#recentAll").onclick = (e) => { e.preventDefault(); showView("scans"); };
loadRecent(); setInterval(() => { if (view === "scan") loadRecent(); }, 30000);

let READY = null, PIPEST = {};
// 2026-11-24 user: "detect if theres already an object on the turntable? so it doesnt display home then lower bed button if
// something is on there already": the backend checks a fresh snapshot (/api/disc_check) every 5 s while the disc is in
// view and nothing is placed yet; homing itself is refused by the backend too when it sees something
let DISCST = null, discBusy = false, discAt = 0;
async function discTick() {
  if (discBusy || Date.now() - discAt < 5000 || !READY || READY.homing || $("#gPlaced").checked || atLoad()) return;
  if (Object.keys(PIPEST).length || JOBS.some((j) => j.running && j.printer)) return;
  if (STATUS && ["printing", "paused"].includes(STATUS.print_state)) return;
  discBusy = true; discAt = Date.now();
  try { DISCST = Object.assign(await post("/api/disc_check"), { at: Date.now() }); } catch { DISCST = null; }
  discBusy = false; renderGuide();
}
async function guideTick() {
  if (view === "setup") { try { READY = await api("/api/ready"); } catch { READY = null; } return; }   // Setup's install check needs Z / homed too
  if (view !== "scan") return;
  try { [READY, PIPEST] = await Promise.all([api("/api/ready"), api("/api/pipeline")]); } catch { READY = null; }
  renderGuide(); discTick();
}
setInterval(guideTick, 2000);
const mins = (s) => s == null ? "" : s < 90 ? "under 2 min" : `about ${Math.round(s / 60)} min`;
function markersCheck(T = TRACK, tT = trackT, live = true) {   // the camera-side check: does the tracker see the disc?
  // 2026-11-22 user: the old "Turntable out of view" "kind of implies that there is a turntable. it should say z level too
  // high/low for turntable detection": the bed height is named, not the turntable. Found once, it stays found while the
  // bed is down for loading (the camera cannot see the disc there).
  const z = READY ? READY.z : null, vr = READY ? READY.view_range : null, moving = !!(READY && READY.homing);
  if (READY && READY.homed && READY.tt_seen && atLoad()) return { key: "markers", ok: true, label: "Turntable found" };
  if (live && !+$("#trackRate").value) return { key: "markers", ok: false, soft: true, label: "Turntable tracking off" };
  if (moving) return { key: "markers", ok: false, soft: true, label: "Bed moving" };
  if (!T || performance.now() - tT > (live ? 5000 : 9000)) return { key: "markers", ok: false, soft: true, label: "Waiting for the camera" };
  const TRACK_ = T, mk = T.n ? ` (${T.n} marker${T.n === 1 ? "" : "s"})` : "";   // no "(0 markers)" (2026-11-22: one line only)   // 2026-11-22 user: the count next to the check text
  if (TRACK_.used >= 3) return { key: "markers", ok: true, label: "Turntable found" + mk };
  // the bed out of the camera's frame (2026-11-21 user): unhomed (Z unknown) or Z outside the range the markers show in
  if (READY && !READY.homed) return { key: "markers", ok: false, label: "Not homed: bed height unknown", fix: "view", fixLabel: "Home and check" };
  if (z != null && vr && z > vr[1]) return { key: "markers", ok: false, label: "Bed too low for the camera" + mk, fix: "view", fixLabel: "Raise bed" };
  if (z != null && vr && z < vr[0]) return { key: "markers", ok: false, label: "Bed too high for the camera" + mk, fix: "view", fixLabel: "Lower bed" };
  return { key: "markers", ok: false, label: "Turntable not found" + mk, tip: "Take the PEI sheet off, then put it on the bed's two pins (on the sheet it slides). Nothing may cover most of the disc." };
}

// 2026-11-23 user: "since setup steps are long enough to have a scroll, it should scroll to the next section when
// advancing": a step further on than before comes into view (the column scrolls, not the page)
const STEPAT = {};
function stepScroll(key, i, els) {
  const prev = STEPAT[key]; STEPAT[key] = i;
  if (i < 0 || prev == null || i <= prev || !els[i] || !els[i].offsetParent) return;
  requestAnimationFrame(() => els[i].scrollIntoView({ behavior: "smooth", block: "nearest" }));
}
const atLoad = () => !!(READY && READY.homed && READY.z != null && READY.z >= READY.load_z - 1);   // bed all the way down
const homedTT = () => !!(READY && READY.homed_tt);   // homed by the app with the turntable on (Z 0 = disc top)
function renderGuide() {
  // what to show: the newest guided run, else any running job, else the setup steps
  const pipe = Object.entries(PIPEST).sort((a, b) => b[1].t - a[1].t)[0];
  const loose = JOBS.filter((j) => j.running).slice(-1)[0];
  const showRun = pipe || loose;
  $("#gSetup").classList.toggle("hidden", !!showRun); $("#gRun").classList.toggle("hidden", !showRun);
  if (showRun) return renderRun(pipe, loose);
  const C = (READY ? READY.checks : [{ ok: false, label: "App backend not answering" }]).concat([markersCheck()]);
  const hard = !!(READY && READY.ok), over = $("#gOverride").checked;
  // something on the disc (fresh check, the disc in view, nothing placed yet): homing would press on it
  const objOn = !!(DISCST && Date.now() - DISCST.at < 15000 && DISCST.state === "object" && !$("#gPlaced").checked && !atLoad());
  const discSeen = !!(DISCST && Date.now() - DISCST.at < 15000 && ["object", "empty"].includes(DISCST.state) && !$("#gPlaced").checked && !atLoad());
  if (discSeen) C.push(objOn && !homedTT() ? { key: "disc", ok: false, label: "Something is on the disc", tip: "Take it off: homing presses the nozzle on the disc centre. Put it back when step 2 says so." }
    : objOn ? { key: "disc", ok: true, label: "Object already on the disc" } : { key: "disc", ok: true, label: "Nothing on the disc" });
  // step 2 says whether to put the object on now (2026-11-20 user: "at the start it would say dont place the object yet.
  // and then once homed etc it would say to place object"): homing probes the disc centre, so not before it is homed
  const chk = (k) => !!(READY && (READY.checks.find((c) => c.key === k) || {}).ok);
  const printingNow = !!(STATUS && ["printing", "paused"].includes(STATUS.print_state));
  // not homed is no prerequisite (2026-11-21 user): Start homes first with the disc empty, then asks for the object
  const homed = !!(READY && READY.homed), homing = !!(READY && READY.homing);
  const holdWhy = !chk("printer") ? "printer not connected" : printingNow ? "the printer is printing" : !chk("free") ? "another job is running" : "";
  const pm = $("#gPlaceMsg"), pc = $("#gPlaced"), lowered = atLoad() && homedTT();   // down AND homed with the turntable
  const stepOk = hard && C.every((c) => c.ok);   // step 1 complete, the turntable included
  if (homing && READY.motion === "homing") { pm.className = "place-msg wait"; pm.textContent = "Homing: don't place the object yet"; }
  else if (holdWhy) { pm.className = "place-msg wait"; pm.textContent = printingNow ? "Don't place the object yet" : `Don't place the object yet: ${holdWhy}`; }   // printing: obvious, no reason (user)
  else if (!homed && pc.checked) { pm.className = "place-msg stop"; pm.textContent = "Take the object off: Start homes first, pressing on the disc centre"; }
  else if (objOn && !homedTT()) { pm.className = "place-msg stop"; pm.textContent = "Take the object off: homing presses on the disc centre"; }
  else if (objOn) { pm.className = "place-msg wait"; pm.textContent = "Object already on the disc: lower the bed, then confirm"; }
  else if (!homed) { pm.className = "place-msg wait"; pm.textContent = over ? "Don't place the object yet: Start homes first" : "Don't place the object yet: step 1 first"; }
  else if (homing && READY.motion === "load") { pm.className = "place-msg wait"; pm.textContent = "Lowering the bed…"; }
  else if (homing) { pm.className = "place-msg wait"; pm.textContent = "Bed moving: don't place the object yet"; }
  else if (!pc.checked && !(stepOk || over)) { pm.className = "place-msg wait"; pm.textContent = "Don't place the object yet: finish step 1"; }
  else if (!lowered && !pc.checked) { pm.className = "place-msg wait"; pm.textContent = "Don't place the object yet: step 1 first"; }
  else { pm.className = "place-msg go"; pm.textContent = pc.checked ? "Object placed" : "Place the object now, centred on the disc"; }   // 2026-11-22 user: + a Continue button
  // 2026-11-22 user: "a continue button after all checks complete, once pressed it lowers bed and says to put object in"
  // the home-and-lower button sits under the checks once they pass (2026-11-22 user: in the checks section, saying it homes)
  // 2026-11-23 user: "after setup checks are good but no button to continue appeared": it needed homed; unhomed, the
  // button homes first (lowerBed(home) asks, disc empty)
  const showLower = !lowered && !pc.checked && !holdWhy && (stepOk || over);
  $("#gLower").classList.toggle("hidden", !showLower); $("#gLower").disabled = homing;
  $("#gLower").textContent = homing ? (READY.motion === "homing" ? "Homing…" : "Lowering the bed…") : homedTT() ? (objOn ? "Lower the bed" : "Lower bed for the object") : "Home, then lower bed";
  $("#gPlacedWrap").classList.toggle("hidden", !lowered && !pc.checked);
  pc.disabled = ((!!holdWhy && !over) || !homed || homing || !lowered || !(stepOk || over)) && !pc.checked;
  $("#gPlacedGo").classList.toggle("hidden", pc.checked); $("#gPlacedGo").disabled = pc.disabled;
  $("#gPlacedUndo").classList.toggle("hidden", !pc.checked);
  const placed = pc.checked, nameOk = /^[A-Za-z0-9_\-]{1,60}$/.test($("#gName").value);
  $("#gChecks").innerHTML = C.map((c) => `<li class="${c.ok ? "ok" : c.soft ? "wait" : "bad"}" title="${esc(c.tip || "")}"><span class="ic">${c.ok ? "&#10003;" : c.soft ? "&hellip;" : "!"}</span><span>${esc(c.label)}</span>`
    + (c.fix === "view" ? `<button class="small fix" data-fix="view">${c.fixLabel || "Move bed"}</button>` : "") + `</li>`).join("");
  const hot = C.find((c) => c.key === "cold" && !c.ok);
  $(".override").classList.toggle("on", over);
  const printing = !!(STATUS && ["printing", "paused"].includes(STATUS.print_state));
  const steps = $$("#gSetup .step");
  // linear steps (2026-11-22 user: "use greyed out sections to show the steps more clearly. steps get un greyed out when
  // you get to them"): 1 checks + bed down -> 2 place the object -> 3 detail + 4 start (the old unhomed Start path:
  // with override, Start homes first, so 3 and 4 open then too)
  const r2 = lowered || placed, r3 = placed || (over && !homed);
  // 2026-11-23 user: "step 3 stays grey, and it skips to 4. i think step 3 and 4 should both light up": the detail has
  // a default, but it is chosen together with Start: both current (step 3 never counts as done)
  const st = [[true, r2], [r2, placed], [r3, false], [r3, false]];   // [reached, done]
  steps.forEach((el, i) => {
    el.classList.toggle("locked", !st[i][0]); el.classList.toggle("done", st[i][0] && st[i][1]);
    el.classList.toggle("cur", st[i][0] && !st[i][1] && st.slice(0, i).every((x, j) => x[1] || j === 2));
  });
  const curs = steps.map((el, i) => el.classList.contains("cur") ? i : -1).filter((i) => i >= 0);
  stepScroll("scan", curs.length ? curs[curs.length - 1] : -1, steps);   // the last one: Start below Detail in view
  const placeOk = homed ? placed : !placed;   // unhomed: the disc must be empty for homing
  $("#gStart").disabled = !((hard || over) && placeOk && nameOk && !printing && !hot && !homing && !(objOn && !homed && !over));
  const d = DETAILS[gDet === "custom" ? CUSTOM.base : gDet];
  $("#gStartHint").textContent = printing ? "The printer is printing." : homing ? ({ homing: "Homing…", load: "Lowering the bed…" }[READY.motion] || "Moving the bed into view…") : hot ? "Wait for the nozzle to cool." : !(hard || over) ? "Fix the checks marked !"
    : !homed && placed ? "Take the object off and untick step 2: Start homes first."
    : objOn && !homedTT() && !over ? "Take the object off the disc: homing comes first."
    : !homed && nameOk ? "Homes first, then asks you to place the object."
    : !placed && homed && !lowered ? (homedTT() ? "Lower the bed in step 1." : "Home and lower the bed in step 1.")
    : !placed && homed ? "Tick step 2 when the object is in place."
    : !nameOk ? "Name: letters, digits, - and _ only."
    : `~${d.scan} min scan${$("#gAuto").checked ? ` + ~${d.proc} min build` : ""}${gDet === "custom" ? " (preset times)" : ""}${over && !hard ? " · checks overridden" : ""}`;
}

async function lowerBed(home = false) {   // (home first, then) bed all the way down for the object; true when it got there
  try { await post("/api/load", { home, ignore_disc: $("#gOverride").checked }); } catch (e) { toast("bed not lowered: " + e.message, 7000); return false; }
  const t0 = Date.now(); let r = READY;
  do { await new Promise((ok) => setTimeout(ok, 1000)); try { r = await api("/api/ready"); READY = r; renderGuide(); } catch {} }
  while (r && r.homing && Date.now() - t0 < 600000);
  if (!r || r.home_err || !atLoad()) { toast("bed not lowered" + (r && r.home_err ? ": " + r.home_err : ""), 7000); return false; }
  return true;
}
$("#gLower").onclick = async () => {
  const home = !homedTT();
  // 2026-11-24 user: "home and lower doesnt need a confirmation prompt anymore": the disc check saw it empty (and the
  // backend refuses homing when it sees something). The question stays only when the check could not see the disc.
  const seenEmpty = !!(DISCST && Date.now() - DISCST.at < 15000 && DISCST.state === "empty");
  if (home && !seenEmpty && !await ask({ title: "Home with the turntable?", text: "The printer homes again so heights start at the disc top. The nozzle presses on the disc centre: nothing on the disc. Then the bed goes down for the object.", ok: "Home and lower", kind: "warn" })) return;
  $("#gLower").disabled = true; await lowerBed(home); renderGuide();
};
$("#gStart").onclick = async () => {
  const name = $("#gName").value.trim();
  try {
    const ex = (await api("/api/scans")).find((s) => s.name === name);
    if (ex && !await ask({ title: `Continue ${name}?`, text: "This name exists: the scan continues where it stopped (same object, same placement). For a new object, use a new name.", ok: "Continue" })) return;
  } catch {}
  if (!(READY && READY.homed)) {   // home first, disc empty (homing presses on the disc centre), then the object goes on
    if (!await ask({ title: "Home first?", text: "The printer homes first. The turntable must be on the bed's pins (PEI sheet off) with nothing on it: the nozzle presses on the disc centre. You place the object after.", ok: "Home", kind: "warn" })) return;
    $("#gStart").disabled = true;
    try { await post("/api/home", { ignore_disc: $("#gOverride").checked }); } catch (e) { return toast("not homed: " + e.message, 7000); }
    const t0 = Date.now(); let r = READY;
    do { await new Promise((ok) => setTimeout(ok, 1500)); try { r = await api("/api/ready"); READY = r; renderGuide(); } catch {} }
    while (r && r.homing && Date.now() - t0 < 480000);
    if (!r || !r.homed) return toast("homing failed" + (r && r.home_err ? ": " + r.home_err : ""), 8000);
    if (!await lowerBed()) return;
    if (!await ask({ title: "Place the object", text: "Put it on the disc centre.", ok: "Start scan" })) return;
    $("#gPlaced").checked = true;
  }
  const o = gDet === "custom" ? customOptions() : { detail: gDet, drive: "front", local_rec: true };
  o.auto_process = $("#gAuto").checked;
  try {
    await post("/api/jobs", { kind: "scan", name, options: o });
    toast("scan started: the printer will move"); $("#gPlaced").checked = false; $("#gOverride").checked = false; guideTick(); pollStatus();
  } catch (e) { toast("not started: " + e.message, 7000); }
};

function stepsFor(stage, phase, withRef) {
  const S = ["Measure the object height", "Scan all around", ...(withRef ? ["Scan the empty disc"] : []), "Build the 3-D model", "Done"];
  let cur = 0;
  if (stage === "scan") cur = /Measuring|Starting/.test(phase || "") ? 0 : 1;
  else if (stage === "need_reference" || stage === "reference") cur = 2;
  else if (stage === "process") cur = withRef ? 3 : 2;
  else if (stage === "done") cur = S.length;
  else if (stage === "failed" || stage === "stopped") cur = -1;
  return S.map((s, i) => `<li class="${i < cur ? "done" : i === cur ? "cur" : ""}">${s}</li>`).join("");
}
let gLogOpen = false;
$("#gDetails").onclick = () => { gLogOpen = !gLogOpen; $("#gLog").classList.toggle("hidden", !gLogOpen); $("#gDetails").textContent = gLogOpen ? "Hide log" : "Show log"; renderGuide(); };
const REF_USED = {};
async function renderRun(pipe, loose) {
  const [name, P] = pipe || [loose.root, null];
  // 2026-11-24 user: "the show log button in scan tab didnt show anything": a finished / failed / stopped run's record
  // has no job id any more, so the log (most wanted after an error) stayed empty: the scan's latest job then
  const job = P ? (JOBS.find((j) => j.id === P.job) || JOBS.filter((j) => j.root === name).slice(-1)[0]) : loose;
  const pr = (job && job.progress) || {};
  const stage = P ? P.stage : loose.kind;
  if (P && ["need_reference", "reference"].includes(stage)) REF_USED[name] = true;
  const withRef = !!REF_USED[name];
  const det = P && (DETAILS[P.detail] || DETAILS.standard);
  $("#gRunTitle").textContent = !P && loose.kind === "library" ? "Recording the background" : name + (P ? ` · ${P.custom ? "Custom" : det.label}` : ` · ${loose.kind}`);
  $("#gSteps").innerHTML = P ? stepsFor(stage, pr.phase, withRef) : "";
  $("#gBar").style.width = `${Math.round((stage === "done" ? 1 : pr.frac || 0) * 100)}%`;
  $("#gPhase").textContent = stage === "done" ? "Finished" : stage === "need_reference" ? "Waiting for you" : stage === "failed" ? "Stopped with an error"
    : stage === "stopped" ? "Stopped" : (pr.phase || "Starting…");
  let eta = pr.eta != null ? `${mins(pr.eta)} left` : "";
  if (P && stage === "scan" && pr.eta != null) eta += ` · model in ~${Math.round(pr.eta / 60 + det.proc)} min`;
  $("#gEta").textContent = job && job.running ? eta : "";
  const A = $("#gAction"); A.className = "action hidden"; A.innerHTML = "";
  const show = (cls, html) => { A.className = "action " + cls; A.innerHTML = html; };
  const N = encodeURIComponent(name);
  if (P && stage === "need_reference") {
    show("", `<b>Take the object off the disc</b>Lift it straight up; do not turn the disc. The printer then scans the empty disc (~20 min).
      <span class="dim">Record your background once in Setup (step 3) and later scans skip this.</span>
      <div class="btns"><button class="primary" id="gCont">Disc is empty: continue</button></div>`);
    $("#gCont").onclick = async () => { try { await post(`/api/pipeline/${N}/continue`); toast("empty-disc pass started"); guideTick(); } catch (e) { toast(e.message, 6000); } };
  } else if (P && stage === "process") {   // 2026-11-23 user: "there it should say scan done, printer is free to use now"
    show("good", `<b>Scan done: the printer is free</b>Take the object off and use the printer as you like. The model builds on this PC.`);
  } else if (P && stage === "done") {
    const kj = JOBS.filter((j) => j.root === name && j.kind === "process").slice(-1)[0];
    show("good", `<b>Your 3-D model is ready</b>${kj?.kept?.length ? `<span class="dim">Previous model kept for comparison.</span>` : ""}
      <div class="btns"><button class="primary" id="gView">View the model</button>
      <a class="btn" href="/api/export/${N}?fmt=stl">STL</a><a class="btn" href="/api/export/${N}?fmt=ply">PLY with color</a><a class="btn" href="/api/export/${N}?fmt=3mf" title="Snapmaker Orca project for the U1: the model painted in its main colors, up to 4 filaments">3MF (<span class="gCol">colors</span>)</a><button id="gOrca" title="Open in Snapmaker Orca, painted in the model's main colors">Open in Orca (<span class="gCol">colors</span>)</button><button id="gOrca1" title="Open in Snapmaker Orca with one filament">Open in Orca (1 color)</button>
      <button id="gNew">New scan</button></div>`);
    $("#gView").onclick = () => { showView("scans"); openScan(name); };
    $("#gOrca").onclick = () => openInOrca(name, $("#gOrca"), 4);
    $("#gOrca1").onclick = () => openInOrca(name, $("#gOrca1"), 1);
    if (!$("#gOrca")._pal) {   // the colour count on this card too (the server makes the colour 3MF on the first ask)
      $("#gOrca")._pal = true; let n = 0;
      const t = setInterval(async () => {
        const p = await api(`/api/palette/${N}`).catch(() => null);
        if (p) $$(".gCol").forEach((s) => s.textContent = `${p.length} color${p.length > 1 ? "s" : ""}`);
        if (p || ++n > 90 || !$("#gOrca")) clearInterval(t);
      }, 2000);
    }
    $("#gNew").onclick = async () => { await post(`/api/pipeline/${N}/dismiss`); $("#gName").value = defaultName(); guideTick(); };
  } else if (P && (stage === "failed" || stage === "stopped")) {
    const wasScan = !/process/i.test(P.msg || "") && !REF_USED[name] && !(JOBS.some((j) => j.root === name && j.kind === "process"));
    show("badx", `<b>${stage === "stopped" ? "Stopped" : "Something went wrong"}</b><span class="dim">${esc(P.msg || "")}</span>
      <div class="btns"><button class="primary" id="gResume">${wasScan ? "Continue the scan" : "Build the model again"}</button><button id="gDismiss">Close</button></div>`);
    $("#gResume").onclick = async () => {
      try {
        const popts = P.popts || { detail: P.detail };
        if (wasScan) await post("/api/jobs", { kind: "scan", name, options: { detail: P.detail, drive: "front", local_rec: true, auto_process: true, process: popts } });
        else await post("/api/jobs", { kind: "process", name, options: popts });
        toast("restarted"); guideTick();
      } catch (e) { toast(e.message, 6000); }
    };
    $("#gDismiss").onclick = async () => { await post(`/api/pipeline/${N}/dismiss`); guideTick(); };
  }
  const sb = $("#gStop"); sb.classList.toggle("hidden", !(job && job.running));
  if (job && job.running) {
    const lib = job.kind === "library";
    sb.textContent = job.kind === "process" ? "Stop building" : job.stop_requested ? "Stopping after this step…" : lib ? "Stop recording" : "Stop the scan";
    sb.disabled = !!job.stop_requested;
    sb.onclick = async () => {
      const q = job.kind === "process" ? { title: "Stop building the model?", text: "You can build it again from My scans." }
                                       : lib ? { title: "Stop recording?", text: "It stops after the current angle. Continue later from Setup." }
                                       : { title: "Stop the scan?", text: "It stops before the next turn. You can continue it later." };
      if (!await ask({ ...q, ok: "Stop", kind: "danger" })) return;
      try { toast((await post(`/api/jobs/${job.id}/stop`)).msg, 6000); } catch (e) { toast(e.message); }
    };
  }
  const W = (job && job.warnings) || [];
  const wb = $("#gWarn");
  if (W.length && job.kind === "scan") {
    const w = W[W.length - 1];
    wb.innerHTML = `<b>Toolhead path not clear (${W.length}×)</b>Something may stick out towards the front.${w.image ? ` <a href="/api/file/${N}/${encodeURIComponent(w.image)}" data-lb="Toolhead path check">Picture</a>` : ""}`;
    wb.title = w.text; wb.classList.remove("hidden");
  } else wb.classList.add("hidden");
  if (gLogOpen && job) { const L = await fetchLog(job.id); const pre = $("#gLog"); pre.textContent = L.lines.slice(-30).join("\n"); pre.scrollTop = pre.scrollHeight; }
}


// bring the disc into the camera's view; unhomed: it homes first, so the disc must be empty (2026-11-21 user)
$("#gChecks").onclick = async (e) => {
  const b = e.target.closest("button[data-fix=view]"); if (!b || !READY) return;
  const home = !READY.homed;
  if (home && !await ask({ title: "Home first?", text: "The printer is not homed, so it homes first. The turntable must be on the bed's pins (PEI sheet off) with nothing on it: the nozzle presses on the disc centre.", ok: "Home and move", kind: "warn" })) return;
  b.disabled = true;
  try { await post("/api/view", { home, ignore_disc: $("#gOverride").checked }); toast(home ? "homing, then the disc comes into view" : "moving the disc into view"); }
  catch (err) { toast("not moved: " + err.message, 7000); }
  guideTick();
};

// ------------------------------------------------------------------ turntable kit 3-D preview (2026-11-21, user: "app should
// display what the turntable print plates look like, displayed in 3d"): the bundled STLs (print orientation, disc frame:
// axis at x=y=0) on the U1 bed (270 x 270), coloured with the filament chosen for each role. Disc: printed pattern down
// (Flip shows the pattern). Installed: base on the bare bed, disc pattern up on it, top 10.2 mm above the bed
// (turntable_kit/geometry.json).
// 2026-11-21 user: "needs to show up as side to side, showing both. like different plates in a slicer file": plate 1
// (disc) and plate 2 (base) as two U1 beds next to each other, parts as printed; Turn over shows the other side up
// (the disc's marker pattern prints face down). Installed: the assembled turntable on one bed.
// 2026-11-22 user: "make this part two parts, each a viewport, with synced controls/camera angle. the button to print
// and print info should be under each plate viewport directly": one viewport per plate (its own bed, part centred as
// sliced), the cameras move together (the one being dragged leads), Turn over per plate, the plate's info and Print
// button right under its viewport. (The Installed view went with the single canvas.)
const KV = { v: {}, geo: {}, lead: null, busy: false, again: false, loop: false };
const KV_PARTS = { disc: [["disc_ivory", "light"], ["disc_pattern", "dark"]], base: [["base", "light"]] };
function stlParse(buf) {   // binary STL -> BufferGeometry
  const dv = new DataView(buf), n = dv.getUint32(80, true), pos = new Float32Array(n * 9);
  for (let i = 0; i < n; i++) { const o = 84 + i * 50 + 12; for (let k = 0; k < 9; k++) pos[i * 9 + k] = dv.getFloat32(o + k * 4, true); }
  const g = new THREE.BufferGeometry(); g.setAttribute("position", new THREE.BufferAttribute(pos, 3)); g.computeVertexNormals(); return g;
}
function kvGeo(name) {
  if (!KV.geo[name]) KV.geo[name] = fetch(`/kit/${name}.stl`).then((r) => { if (!r.ok) throw new Error(name + ".stl missing"); return r.arrayBuffer(); }).then(stlParse);
  return KV.geo[name];
}
function kvBed(name) {   // a 270 x 270 U1 build plate: grid every 10 mm, outline
  const c = document.createElement("canvas"); c.width = c.height = 1080; const x = c.getContext("2d");
  x.fillStyle = "#2a2622"; x.fillRect(0, 0, 1080, 1080);
  x.strokeStyle = "#37312a"; x.lineWidth = 2;
  for (let i = 40; i < 1080; i += 40) { x.beginPath(); x.moveTo(i, 0); x.lineTo(i, 1080); x.stroke(); x.beginPath(); x.moveTo(0, i); x.lineTo(1080, i); x.stroke(); }
  const tex = new THREE.CanvasTexture(c); tex.anisotropy = 4; tex.colorSpace = THREE.SRGBColorSpace;
  const side = new THREE.MeshStandardMaterial({ color: 0x221f1b, roughness: .9 });
  const box = new THREE.Mesh(new THREE.BoxGeometry(270, 270, 2), [side, side, side, side, new THREE.MeshStandardMaterial({ map: tex, roughness: .95 }), side]);
  box.position.z = -1.01;
  const edge = new THREE.LineSegments(new THREE.EdgesGeometry(new THREE.BoxGeometry(270, 270, 2)), new THREE.LineBasicMaterial({ color: 0x5a5146 }));
  edge.position.z = -1.01;
  const g = new THREE.Group(); g.add(box, edge);
  if (name) g.add(kvTag(name));
  return g;
}
function kvTag(name) {   // the plate's name on a tab in front of its front edge (2026-11-22 user: "show the plate name on the 3d viewer plate itself"; the disc covers the plate top)
  const c = document.createElement("canvas"); c.width = 512; c.height = 112; const x = c.getContext("2d");
  x.fillStyle = "#2a2622"; x.beginPath(); x.roundRect(0, 0, 512, 112, [0, 0, 28, 28]); x.fill();
  x.fillStyle = "#ede6da"; x.font = "600 64px Bahnschrift, system-ui, 'Segoe UI', sans-serif"; x.textAlign = "center"; x.textBaseline = "middle"; x.fillText(name, 256, 60);
  const tex = new THREE.CanvasTexture(c); tex.anisotropy = 4; tex.colorSpace = THREE.SRGBColorSpace;
  const m = new THREE.Mesh(new THREE.PlaneGeometry(110, 24), new THREE.MeshBasicMaterial({ map: tex, transparent: true }));
  m.position.set(0, -135 - 12, -0.02); return m;
}
function kvMsg(el, text) {
  let m = el.querySelector(".kv-msg");
  if (!text) { if (m) m.remove(); return; }
  if (!m) { m = document.createElement("div"); m.className = "kv-msg"; el.appendChild(m); }
  m.textContent = text;
}
function kvView(key, el) {   // one plate's viewport: renderer, scene, camera, orbit controls
  const renderer = new THREE.WebGLRenderer({ antialias: true }); renderer.setPixelRatio(Math.min(2, devicePixelRatio)); el.appendChild(renderer.domElement);
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0x100e0c);
  const camera = new THREE.PerspectiveCamera(30, 1, 5, 6000); camera.up.set(0, 0, 1);
  scene.add(new THREE.HemisphereLight(0xffffff, 0x37312a, 1.5));
  const sun = new THREE.DirectionalLight(0xffffff, 1.7); sun.position.set(-150, -260, 420); scene.add(sun);
  const rim = new THREE.DirectionalLight(0xffffff, 0.5); rim.position.set(200, 250, -150); scene.add(rim);
  const controls = new OrbitControls(camera, renderer.domElement); controls.enableDamping = true;
  const V = { key, el, renderer, scene, camera, controls, items: [], flip: false };
  controls.addEventListener("start", () => { KV.lead = V; });
  const size = () => { const w = el.clientWidth, h = el.clientHeight; if (!w || !h) return; renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix(); kvFrame(V); };
  new ResizeObserver(size).observe(el); size();
  return V;
}
function kvFrame(V) {   // one 270 mm plate filling the view, seen from the front, 42 deg down (the others follow)
  const halfW = 150, halfD = 150, vf = THREE.MathUtils.degToRad(V.camera.fov) / 2, hf = Math.atan(Math.tan(vf) * Math.max(.5, V.camera.aspect));
  // (the front edge is nearer the camera by ~halfD cos(el), and widest in the picture: it sets the width)
  const el = THREE.MathUtils.degToRad(42), d = Math.max(halfW / Math.tan(hf) + halfD * Math.cos(el), halfD * Math.sin(el) * 1.25 / Math.tan(vf)) * 1.03;
  V.controls.target.set(0, 0, 0); V.camera.position.set(0, -d * Math.cos(el), d * Math.sin(el)); V.controls.update();
  KV.lead = V;
}
function kvLoop() {   // render every viewport; the leading camera's pose is copied to the others
  if (KV.loop) return; KV.loop = true;
  const f = () => {
    requestAnimationFrame(f); if (view !== "setup") return;
    const L = KV.lead, vs = Object.values(KV.v);
    if (L) {
      L.controls.update();
      for (const V of vs) if (V !== L) { V.camera.position.copy(L.camera.position); V.camera.quaternion.copy(L.camera.quaternion); V.controls.target.copy(L.controls.target); }
    }
    for (const V of vs) V.renderer.render(V.scene, V.camera);
  };
  f();
}
function kvColours() {
  const rec = (KIT && KIT.kit.recommended) || { dark: "#3A3A3A", light: "#ECE7DA" };
  const H = KIT && KIT.heads, pick = (k) => (H && KSEL && KSEL[k] != null && H[KSEL[k]] && H[KSEL[k]].loaded) ? H[KSEL[k]].colour : rec[k];
  return { dark: pick("dark"), light: pick("light") };
}
function kvPart(geos, parts, col, flip) {   // parts lying on z = 0 as printed (or turned over in place)
  const g = new THREE.Group();
  for (const [n, role] of parts) g.add(new THREE.Mesh(geos[n], new THREE.MeshStandardMaterial({ color: new THREE.Color(col[role]), roughness: .7, metalness: 0 })));
  if (flip) { const o = new THREE.Group(); o.add(g); g.rotation.x = Math.PI; o.updateMatrixWorld(true); const b = new THREE.Box3().setFromObject(o); g.position.z = -b.min.z; return o; }
  return g;
}
function kvSetup(plates) {   // build the plate columns once (renderKit only refreshes their info)
  const box = $("#kPlates"), keys = plates.map((p) => p.key).join();
  KV.names = Object.fromEntries(plates.map((p) => [p.key, p.name]));
  if (box.dataset.keys === keys) return;
  for (const V of Object.values(KV.v)) V.renderer.dispose();
  KV.v = {}; KV.lead = null; kvLastCol = ""; box.dataset.keys = keys;
  box.innerHTML = plates.map((p, i) => `<div class="kpcol" data-plate="${p.key}"><div class="kview3d"><span class="kv-cap"></span>
      <button class="small kv-flip" data-flip="${p.key}">Turn over</button></div><div class="kplate"></div></div>`).join("");
  for (const c of $$("#kPlates .kpcol")) {
    try { KV.v[c.dataset.plate] = kvView(c.dataset.plate, c.querySelector(".kview3d")); }
    catch (e) { kvMsg(c.querySelector(".kview3d"), "Preview unavailable: " + e.message); }
  }
  kvLoop();
}
async function kvShow() {
  if (KV.busy) { KV.again = true; return; }
  KV.busy = true;
  const col = kvColours();
  try {
    const names = ["disc_ivory", "disc_pattern", "base"], loaded = await Promise.all(names.map(kvGeo)), geos = {};
    names.forEach((n, i) => { geos[n] = loaded[i]; });
    for (const V of Object.values(KV.v)) {
      for (const it of V.items) V.scene.remove(it); V.items = [];
      const parts = KV_PARTS[V.key]; if (!parts) continue;
      const bed = kvBed((KV.names || {})[V.key]), part = kvPart(geos, parts, col, V.flip), bb = new THREE.Box3().setFromObject(part);   // centred on its plate (as sliced)
      part.position.x = -(bb.min.x + bb.max.x) / 2; part.position.y = -(bb.min.y + bb.max.y) / 2;
      V.scene.add(bed, part); V.items.push(bed, part); kvMsg(V.el, "");
      V.el.querySelector(".kv-cap").textContent = V.key === "disc" ? (V.flip ? "Pattern side" : "As printed: pattern face down") : (V.flip ? "Turned over" : "As printed");
      V.el.querySelector(".kv-flip").textContent = V.flip ? "As printed" : "Turn over";
    }
  } catch (e) { for (const V of Object.values(KV.v)) kvMsg(V.el, "Preview unavailable: " + e.message); }
  KV.busy = false;
  if (KV.again) { KV.again = false; return kvShow(); }
}
let kvLastCol = "";
function kvRefresh() {   // first show, and recolour when the role choice changes
  const c = JSON.stringify(kvColours());
  if (c !== kvLastCol) { kvLastCol = c; kvShow(); }
}

// ------------------------------------------------------------------ Setup step 1: the printer (2026-11-23, user: "make it a fully
// fleshed out app that anyone with a u1 can use. could you make it work on base firmware too?"): its address typed or
// found on the network, checked (a U1? which firmware? which camera?), then saved
// 2026-11-23 user: "it should find the printer automatically. with a layout like that [a printer row: picture, name] with
// ip underneath. manual ip typing is another option": Setup searches the network when it opens, lists each U1 as a row
// (picture, name, address + firmware underneath), one found + none set up = connected straight away
let PRN = null, PRNCHK = null, PRNFOUND = null, prnBusy = false, prnSearching = false, prnAuto = false, prnTrying = "";
const prnOk = () => !!(PRN && PRN.configured && STATUS && STATUS.ok);
const bareHost = (h) => (h || "").trim().replace(/^https?:\/\//, "").replace(/\/$/, "");
const U1PIC = `<svg viewBox="0 0 44 44" aria-hidden="true"><rect x="5" y="3" width="34" height="38" rx="3" fill="#3a3530" stroke="#5a5249"/>
  <rect x="9" y="7" width="26" height="25" rx="1.5" fill="#15120f" stroke="#4a433b"/><rect x="11" y="10" width="22" height="2" rx="1" fill="#6b6257"/>
  <rect x="19" y="11" width="6" height="6" rx="1" fill="#ff7a1a"/><rect x="12" y="27" width="20" height="2" rx="1" fill="#6b6257"/>
  <rect x="26" y="34.5" width="9" height="4" rx="1" fill="#15120f" stroke="#4a433b"/></svg>`;
function prnSummary(c) {
  if (!c) return "";
  if (!c.reachable) return `<div class="bad">! No printer answers at ${esc(bareHost(c.host))}. Check the address, and that the printer is on.</div>`;
  if (!c.u1) return `<div class="bad">! Not a Snapmaker U1${c.machine ? ` (${esc(c.machine)})` : ""}</div>`;
  return c.camera ? "" : `<div class="warn">&#9888; The camera is not answering: open it once on the printer's screen, then try again.</div>`;
}
const fwTxt = (p) => p.extended ? "extended" : p.extended === false ? "stock" : "";   // the version: the row's tooltip
// 2026-11-23 user: "people might have multiple u1 on their network, thats why it needs to be a dropdown if there are
// multiple": one row (the printer in use, else the only one found); with several, a chevron opens the list
let PRNMENU = false;
const CHEV = `<svg class="prnchev" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
function renderPrinter() {
  const ok = prnOk(), cur = PRN && PRN.configured ? bareHost(PRN.host) : "";
  // the printers: the one in use (also when the search did not find it), then the U1s found
  const rows = [], seen = new Set();
  if (cur) { const f = (PRNFOUND || []).find((p) => bareHost(p.host) === cur); rows.push(Object.assign({ u1: true }, f || {}, { host: cur })); seen.add(cur); }
  for (const p of PRNFOUND || []) if (p.u1 && !seen.has(bareHost(p.host))) { rows.push(Object.assign({}, p, { host: bareHost(p.host) })); seen.add(bareHost(p.host)); }
  const multi = rows.length > 1; if (!multi) PRNMENU = false;
  const name = (p) => `${esc(p.machine || "Snapmaker U1")}${multi && p.serial_tail ? ` <span class="dim">…${esc(p.serial_tail)}</span>` : ""}`;
  const sub = (p) => [esc(p.host), p.host === cur && CAMMODE === "stock" ? "stock" : fwTxt(p)].filter(Boolean).join(" · ");
  const state = (p) => {
    const inUse = p.host === cur, pending = inUse && !ok && (!STATUS || STATUS.pending || STATUS.setup);   // a fresh address: its first answer is a few seconds away
    return prnBusy && prnTrying === p.host || pending ? `<span class="dim">Connecting…</span>` : inUse ? (ok ? `<span class="ok">&#10003; Connected</span>` : `<span class="warn">&#9888; Not answering</span>`)
      : `<span class="prnuse">Connect</span>`;
  };
  const tip = (p) => p.firmware ? ` title="firmware ${esc(p.firmware)}"` : "";
  const top = rows.find((p) => p.host === cur) || (multi ? null : rows[0]);
  let html = "";
  if (rows.length) {
    const head = top
      ? `<button class="prnitem${top.host === cur ? " on" : ""}" ${multi ? `data-menu="1"` : `data-use="${esc(top.host)}"`}${prnBusy ? " disabled" : ""}${tip(top)}><span class="prnpic">${U1PIC}</span>
          <span class="prntxt"><b>${multi ? CHEV : ""}${name(top)}</b><span class="mono">${sub(top)}</span></span>${state(top)}</button>`
      : `<button class="prnitem pick" data-menu="1"${prnBusy ? " disabled" : ""}><span class="prnpic">${U1PIC}</span>
          <span class="prntxt"><b>${CHEV}Choose your printer</b><span class="mono">${rows.length} Snapmaker U1 on this network</span></span>${prnBusy ? state({ host: prnTrying }) : ""}</button>`;
    const menu = multi && PRNMENU ? `<div class="prnmenu">${rows.map((p) => `<button class="prnopt${p.host === cur ? " on" : ""}" data-use="${esc(p.host)}"${tip(p)}>
          <span class="prnpic sm">${U1PIC}</span><span class="prntxt"><b>${name(p)}</b><span class="mono">${sub(p)}</span></span>${p.host === cur ? `<span class="ok">&#10003;</span>` : ""}</button>`).join("")}</div>` : "";
    html = `<div class="prnsel${PRNMENU ? " open" : ""}">${head}${menu}</div>`;
  }
  if (prnSearching) html += `<div class="prnmsg dim"><span class="spin"></span> Looking for printers on this network…</div>`;
  else if (PRNFOUND && !rows.length) html += `<div class="prnmsg dim">No Snapmaker U1 found on this network${PRNFOUND.nets && PRNFOUND.nets.length ? ` (${esc(PRNFOUND.nets.join(", "))})` : ""}. Is it on, and on the same network?</div>`;
  const F = $("#kFound"); if (F._html !== html) { F._html = html; F.innerHTML = html; }   // unchanged: keep the DOM (a click mid-render must land)
  $("#kFind").disabled = prnSearching || prnBusy;
  // a manual address: its check result
  $("#kPrnInfo").innerHTML = PRNCHK ? prnSummary(PRNCHK) : "";
  $("#kPrnCard").classList.toggle("done", ok);
  const man = !$("#kManual").classList.contains("hidden"), c = $("#kConnect");
  c.disabled = prnBusy || !bareHost($("#kHost").value); c.textContent = prnBusy && prnTrying === bareHost($("#kHost").value) ? "Checking…" : "Connect";
  $("#kManBtn").classList.toggle("hidden", man);
  // search by itself the first time Setup shows this step
  if (!prnAuto && view === "setup" && !$("#kPrnPane").classList.contains("hidden")) { prnAuto = true; prnSearch(); }
}
async function prnSearch() {
  if (prnSearching) return;
  prnSearching = true; renderPrinter();
  try { const r = await api("/api/printer/discover"); PRNFOUND = r.found; PRNFOUND.nets = r.nets; }
  catch (e) { PRNFOUND = []; toast("search failed: " + e.message); }
  prnSearching = false; renderPrinter();
  const u1s = PRNFOUND.filter((p) => p.u1);
  if (u1s.length === 1 && !(PRN && PRN.configured) && !prnBusy) prnConnect(bareHost(u1s[0].host));   // the only one: use it
  else if (u1s.length > 1 && !(PRN && PRN.configured)) { PRNMENU = true; renderPrinter(); }   // several, none chosen yet: the list open
}
async function prnConnect(host) {
  host = bareHost(host); if (!host || prnBusy) return;
  prnBusy = true; prnTrying = host; PRNCHK = null; renderPrinter();
  try {
    const c = await post("/api/printer/check", { host });
    if (c.reachable && c.u1) {
      await post("/api/printer", { host }); toast(`connected to ${host}`); PRN = await api("/api/printer");
      if (!c.camera) PRNCHK = c;
      $("#kManual").classList.add("hidden"); $("#kHost").value = "";
    } else PRNCHK = c;
  } catch (e) { PRNCHK = { host, reachable: false, error: e.message }; }
  prnBusy = false; prnTrying = ""; renderPrinter(); kitTick();
}
$("#kFind").onclick = (e) => { e.stopPropagation(); PRNCHK = null; prnSearch(); };
$("#kFound").addEventListener("click", (e) => {
  if (e.target.closest("button[data-menu]")) { PRNMENU = !PRNMENU; renderPrinter(); return; }
  const b = e.target.closest("button[data-use]"); if (!b) return;
  PRNMENU = false;
  if (b.classList.contains("on") && prnOk()) { renderPrinter(); return; }
  prnConnect(b.dataset.use);
});
document.addEventListener("click", (e) => { if (PRNMENU && !e.target.closest(".prnsel")) { PRNMENU = false; renderPrinter(); } });
document.addEventListener("keydown", (e) => { if (PRNMENU && e.key === "Escape") { PRNMENU = false; renderPrinter(); } });
$("#kManBtn").onclick = () => { $("#kManual").classList.remove("hidden"); renderPrinter(); $("#kHost").focus(); };
$("#kHost").addEventListener("input", renderPrinter);
$("#kHost").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#kConnect").click(); });
$("#kConnect").onclick = () => prnConnect($("#kHost").value);

// ------------------------------------------------------------------ Turntable setup (2026-11-20): bundled print files,
// loaded filament per head, black + white recommended, any head for either colour, other colours optional (warned)
let KIT = null, KSEL = null, KEVAL = null, kitBusy = false, BG = null, CAM = null;
const hm = (m) => m >= 60 ? `${Math.floor(m / 60)} h ${pad(m % 60)} min` : `${m} min`;
async function kitTick() {
  if (kitBusy) return; kitBusy = true;
  try {
    [KIT, BG, PRN, CAM] = await Promise.all([api("/api/kit"), api("/api/background").catch(() => null), api("/api/printer").catch(() => PRN), api("/api/camera").catch(() => CAM)]);
    if (!KSEL && KIT.suggest) { KSEL = { ...KIT.suggest }; KEVAL = KIT.eval; }
    renderKit();
  } catch (e) { $("#kHeads").innerHTML = `<p class="dim">${esc(e.message)}</p>`; }
  kitBusy = false;
}
setInterval(() => { if (view === "setup") kitTick(); }, 3000);
async function kitEvaluate() {
  try { KEVAL = await post("/api/kit/check", KSEL || {}); } catch (e) { KEVAL = { ok: false, problems: [e.message] }; }
  renderKit();
}
function headLabel(h) { return `Head ${h.head + 1} · ` + (h.loaded ? `${h.name} ${h.type}${h.sub ? " " + h.sub : ""}` : "empty"); }
function kitPlate(p) {   // the plate's PLA (default) or PETG variant for the chosen heads (kit.json "variants")
  const m = KEVAL && KEVAL.material, v = m && m !== (p.material || "PLA") && p.variants ? p.variants[m] : null;
  return v ? { ...p, ...v, material: m } : { ...p, material: p.material || "PLA" };
}
function renderKit() {
  if (!KIT) return;
  const H = KIT.heads, S = KIT.setup || {}, pr = S.printed || {};
  if (!H) { $("#kHeads").innerHTML = `<p class="dim">Printer not answering: the loaded filament shows when it is online.</p>`; }
  else {
    const role = (i) => KSEL && KSEL.dark === i ? "pattern" : KSEL && KSEL.light === i ? "disc + base" : "";
    $("#kHeads").innerHTML = H.map((h) => `<div class="khead ${h.loaded ? "" : "empty"} ${role(h.head) ? "sel" : ""}">
        <span class="sw big" style="background:${h.loaded ? h.colour : "transparent"}"></span>
        <div><b>Head ${h.head + 1}</b><span class="dim">${h.loaded ? esc(`${h.name} · ${h.vendor} ${h.type} ${h.sub}`) : "no filament"}</span></div>
        ${role(h.head) ? `<span class="krole">${role(h.head)}</span>` : ""}</div>`).join("");
    for (const [id, k] of [["#kDark", "dark"], ["#kLight", "light"]]) {
      const sel = $(id), want = KSEL ? KSEL[k] : null;
      const html = `<option value="">choose…</option>` + H.map((h) => `<option value="${h.head}" ${h.loaded ? "" : "disabled"}>${esc(headLabel(h))}</option>`).join("");
      if (sel._html !== html) { sel.innerHTML = html; sel._html = html; }
      if (document.activeElement !== sel) sel.value = want == null ? "" : String(want);
    }
  }
  // recommended colour per picker: green tick when the chosen head is it, amber when not
  for (const [id, k, kind] of [["#kWantDark", "dark", "black"], ["#kWantLight", "light", "white"]]) {
    const i = KSEL ? KSEL[k] : null, h = H && i != null ? H[i] : null, good = !!(h && h.loaded && h.kind === kind && /^PLA/i.test(h.type));
    $(id).classList.toggle("ok", good); $(id).classList.toggle("off", !!h && !good);
  }
  // the verdict
  const E = KEVAL, ev = $("#kEval"), other = $("#kOther").checked;
  $("#kOtherWrap").classList.toggle("hidden", !(E && E.ok && !E.recommended));
  if (!E) ev.innerHTML = H ? `<span class="bad">Load two PLA filaments, then choose a head for each color.</span>` : "";
  else if (!E.ok) ev.innerHTML = E.problems.map((p) => `<div class="bad">! ${esc(p)}</div>`).join("");
  else if (E.recommended) ev.innerHTML = E.material === "PETG" ? "" : `<div class="ok">&#10003; Black and white: recommended</div>`;
  else ev.innerHTML = `<div class="warn" title="${esc(E.note || "")}">&#9888; Not black and white (contrast ${E.contrast}:1) <span class="dim small">· markers may track worse</span></div>`;
  if (E && E.ok && E.material === "PETG") ev.innerHTML += `<div class="warn" title="${esc(E.material_note || "")}">&#9888; PETG: not recommended <span class="dim small">· prints with PETG settings</span></div>`;
  const colourOk = !!(E && E.ok && (E.recommended || other));
  // plates
  const st = STATUS || {}, P = KIT.printing, busyPrinter = ["printing", "paused"].includes(st.print_state);
  kvSetup(KIT.kit.plates);
  for (let p of KIT.kit.plates) {
    p = kitPlate(p);
    const g = Object.entries(p.grams).map(([k, v]) => `${Math.round(v)} g ${p.roles[k] === "dark" ? "pattern" : p.key === "base" ? "base" : "disc"}`).join(" + ");
    const mine = P && P.plate === p.key, done = pr[p.key];
    let right;
    if (mine && ["printing", "paused"].includes(P.state)) right = `<div class="kprog"><div class="bar"><div style="width:${Math.round((P.progress || 0) * 100)}%"></div></div><span class="mono dim">${Math.round((P.progress || 0) * 100)}% · ${P.state}</span></div>`;
    else if (done) right = `<span class="ok">&#10003; printed</span> <button class="small" data-unprint="${p.key}">undo</button>`;
    else right = `<button class="primary" data-print="${p.key}" ${colourOk && !busyPrinter && st.ok ? "" : "disabled"}>Print</button>
                  <button class="small" data-mark="${p.key}" title="already printed">have it</button>`;
    const el = $(`#kPlates .kpcol[data-plate="${p.key}"] .kplate`), html = `<div><b>${esc(p.name)}</b> <span class="dim">${esc(p.desc)}</span><br><span class="mono dim">${hm(p.minutes)} · ${g}</span></div><div class="kact">${right}</div>`;
    el.classList.toggle("done", !!done);
    if (el._html !== html) { el.innerHTML = html; el._html = html; }
  }
  $("#kPrintHint").textContent = !st.ok ? "Printer offline." : busyPrinter && !(P && ["printing", "paused"].includes(P.state)) ? "The printer is printing something else." : !colourOk ? (E && E.ok ? "" : "Choose the filament first.")   /* 2026-11-22 user: no "Tick 'Use other colours'" line (step 1 shows the warning + tick) */ : "";
  const allPrinted = KIT.kit.plates.every((p) => pr[p.key]);
  $("#kFilCard").classList.toggle("done", colourOk || allPrinted); $("#kPrintCard").classList.toggle("done", allPrinted);
  $("#kFilCard").classList.toggle("muted", !prnOk()); renderPrinter();
  $("#kInstCard").classList.toggle("muted", !allPrinted); $("#kDone").textContent = S.done ? "Set up ✓" : "Done";
  // 2026-11-23 user: "install says set up but not greyed out": done like the other steps; its button no longer the call to action
  $("#kInstCard").classList.toggle("done", !!S.done); $("#kDone").classList.toggle("primary", !S.done);
  $("#kDone").disabled = !allPrinted;   // 2026-11-22 user: a step's button only works once you get to that step
  // right side = the shown step's display: plates (1 Print), install video (2), background video (3) (2026-11-22 user)
  kitPane(allPrinted, S);
  renderInstCheck(allPrinted, S);
  kvRefresh(); renderCam(); renderBg();
}
// step 4: this printer's camera model (2026-11-30, GitHub issue #1: on another U1 the bundled model put the disc 14.6 mm
// off). tools/calibrate_camera.py via /api/camera: homes on the empty disc first (Z 0 = disc top), ~4 min.
function renderCam() {
  const c = CAM, T = $("#kCamTxt"), btn = $("#kCamBtn"), bar = $("#kCamBar"); if (!c) return;
  if (camLiveOn) camOverlay();
  const S = (KIT && KIT.setup) || {}, j = c.job, run = !!(j && j.running), pr = (j && j.progress) || {}, mine = c.using === "printer";
  const skipped = !!S.cam_skipped && !mine, failed = !!(j && !run && j.rc);
  const date = (t) => new Date(t * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  bar.classList.toggle("hidden", !run); if (run) bar.firstElementChild.style.width = `${Math.round((pr.frac || 0) * 100)}%`;
  btn.dataset.act = run ? "stop" : mine ? "again" : "run";
  btn.textContent = { stop: j && j.stop_requested ? "Stopping…" : "Stop", again: "Calibrate again", run: `Calibrate · ~${c.est_min} min` }[btn.dataset.act];
  btn.disabled = run && j.stop_requested; btn.className = btn.dataset.act === "run" && !skipped ? "primary" : "";
  $("#kCamSkip").classList.toggle("hidden", run || mine || skipped);
  const err = (c.err || "").replace(/^.*?calibration not good enough, nothing changed: /, "");
  if (run) T.innerHTML = `${esc(pr.phase || "Starting")}${pr.eta != null ? ` · ${mins(pr.eta)} left` : ""} · keep the disc empty`;
  else if (failed) T.innerHTML = `<span class="warn-ic">&#9888;</span> Not calibrated: ${esc(err.slice(0, 220))}`;
  else if (mine) {
    const W = (c.info && c.info.warnings) || [];   // installed even with warnings (2026-11-30 user); shown here
    T.innerHTML = `<b>Yours</b>, calibrated ${c.info && c.info.t ? date(c.info.t) : ""}${c.info && c.info.disc_px ? ` · fits to ${c.info.disc_px.toFixed(1)} px` : ""}`
      + (W.length ? `<br><span class="warn-ic">&#9888;</span> ${esc(W[0])}${W.length > 1 ? ` (+${W.length - 1} more)` : ""}` : "");
  }
  else if (skipped) T.innerHTML = `Skipped: using the camera model from another printer`;
  else T.innerHTML = `Measure your printer's camera once, so the app finds the disc exactly`;
  T.title = "The camera sits a little differently in every U1. A model fitted on your printer finds the disc within a fraction of a millimetre.";
  $("#kCamCard").classList.toggle("done", mine || (skipped && !run));
  const reached = !!(S.done || S.skipped || mine || run);
  $("#kCamCard").classList.toggle("muted", !reached); btn.disabled = btn.disabled || !reached; $("#kCamSkip").disabled = !reached;
}
$("#kCamSkip").onclick = async () => { KIT.setup = await post("/api/setup", { cam_skipped: true }); renderKit(); };
$("#kCamBtn").onclick = async () => {
  const act = $("#kCamBtn").dataset.act, j = CAM && CAM.job;
  if (act === "stop") {
    if (!await ask({ title: "Stop the calibration?", text: "It stops after the current move. Nothing changes: the app keeps the camera model it has.", ok: "Stop", kind: "warn" })) return;
    try { toast((await post(`/api/jobs/${j.id}/stop`)).msg, 6000); } catch (e) { toast(e.message, 6000); }
    return kitTick();
  }
  let r = null; try { r = await api("/api/ready"); } catch {}
  const homedTT = !!(r && r.homed && r.homed_tt);
  if (!await ask({ title: act === "again" ? "Calibrate the camera again?" : "Calibrate the camera?",
    text: `About ${CAM.est_min} min. The turntable must be on its pins with nothing on the disc and the nozzle cold${homedTT ? "" : ": the printer homes first, pressing on the disc centre"}. The toolhead then moves over the bed with the bed lowered, and at the end touches two pockets to check the result. Don't open the door while it runs.`,
    ok: homedTT ? "Calibrate" : "Home and calibrate", kind: "warn" })) return;
  $("#kCamBtn").disabled = true;
  try {
    if (!homedTT) {
      await post("/api/home", { always: true }); const t0 = Date.now();
      do { await new Promise((ok) => setTimeout(ok, 1500)); try { r = await api("/api/ready"); } catch {} } while (r && r.homing && Date.now() - t0 < 480000);
      if (!r || !r.homed || !r.homed_tt) throw new Error("homing failed" + (r && r.home_err ? ": " + r.home_err : ""));
    }
    await post("/api/camera"); toast("calibrating the camera");
  } catch (e) { toast("not started: " + e.message, 8000); }
  kitTick();
};
// step 4: the empty-disc background recorded once on this printer (2026-11-22, user: "it should be an option to do the
// reference pass just once for users for better results down the line. not a reference pass every time")
function renderBg() {
  const b = BG, T = $("#kBgTxt"), btn = $("#kBgBtn"), bar = $("#kBgBar"); if (!b) return;
  const o = b.own, j = b.job, run = !!(j && j.running), pr = (j && j.progress) || {};
  const fr = (n, N) => `${n} of ${N} angles`;
  const date = (t) => new Date(t * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  bar.classList.toggle("hidden", !run); if (run) bar.firstElementChild.style.width = `${Math.round((pr.frac || 0) * 100)}%`;
  btn.dataset.act = run ? "stop" : o && o.complete ? "again" : o && o.done ? "continue" : "record";
  btn.textContent = { stop: j && j.stop_requested ? "Stopping…" : "Stop", again: "Record again", continue: "Continue", record: `Record · ~${b.est_min} min` }[btn.dataset.act];
  btn.disabled = run && j.stop_requested; btn.className = btn.dataset.act === "record" || btn.dataset.act === "continue" ? "primary" : "";
  const mine = b.using === "own", S = (KIT && KIT.setup) || {}, skipped = !!S.bg_skipped && !(o && o.complete && mine);
  const tip = "Recorded once on your printer, with the disc empty: cleaner models than the bundled one from another printer.";
  $("#kBgSkip").classList.toggle("hidden", run || !!(o && o.complete && mine) || skipped);
  if (run) T.innerHTML = `Recording ${pr.stations ? fr(pr.stations[0], pr.stations[1]) : "…"}${pr.eta != null ? ` · ${mins(pr.eta)} left` : ""} · keep the disc empty`;
  else if (o && o.complete && mine) T.innerHTML = `<b>Yours</b>, recorded ${date(o.t)}`;
  else if (o && o.complete) T.innerHTML = `Yours has other disc colors: record again`;
  else if (o && o.done) T.innerHTML = `Stopped at ${fr(o.done, o.n)}`;
  else if (skipped && b.using) T.innerHTML = `Skipped: using the bundled one`;
  else if (b.using) T.innerHTML = `Record the empty disc once for cleaner models, or skip`;
  else T.innerHTML = `None matches this disc: each scan adds an empty-disc pass`;
  T.title = tip;
  $("#kBgCard").classList.toggle("done", !!(o && o.complete && mine) || (skipped && !!b.using && !run));
  const reached = !!(((S.done || S.skipped) && camDone(S)) || (o && o.done) || run);   // 2026-11-22 user: greyed until you get to it (2026-11-30: after the camera step)
  $("#kBgCard").classList.toggle("muted", !reached); if (!reached) { btn.disabled = true; $("#kBgSkip").disabled = true; } else $("#kBgSkip").disabled = false;
  if (skipped && !run) btn.className = "";   // still there to record later, not the call to action
}
$("#kBgSkip").onclick = async () => { KIT.setup = await post("/api/setup", { bg_skipped: true }); renderBg(); toast("turntable set up"); showView("scan"); };
$("#kBgBtn").onclick = async () => {
  const act = $("#kBgBtn").dataset.act, j = BG && BG.job;
  if (act === "stop") {
    if (!await ask({ title: "Stop recording?", text: "It stops after the current angle. Continue later from there.", ok: "Stop", kind: "warn" })) return;
    try { toast((await post(`/api/jobs/${j.id}/stop`)).msg, 6000); } catch (e) { toast(e.message, 6000); }
    return kitTick();
  }
  let r = null; try { r = await api("/api/ready"); } catch {}
  const homed = !!(r && r.homed);
  if (!await ask({ title: act === "again" ? "Record the background again?" : "Record the background?",
    text: `About ${BG.est_min} min${act === "continue" ? " in all" : ""}. The turntable must be on the bed with nothing on it${homed ? "" : ": the printer homes first, pressing on the disc centre"}. Don't open the door while it records.`,
    ok: homed ? "Record" : "Home and record", kind: "warn" })) return;
  $("#kBgBtn").disabled = true;
  try {
    if (!homed) {
      await post("/api/home"); const t0 = Date.now();
      do { await new Promise((ok) => setTimeout(ok, 1500)); try { r = await api("/api/ready"); } catch {} } while (r && r.homing && Date.now() - t0 < 480000);
      if (!r || !r.homed) throw new Error("homing failed" + (r && r.home_err ? ": " + r.home_err : ""));
    }
    await post("/api/background", { again: act === "again" }); toast("recording the background");
  } catch (e) { toast("not started: " + e.message, 8000); }
  kitTick();
};
for (const [id, k] of [["#kDark", "dark"], ["#kLight", "light"]])
  $(id).onchange = (e) => { KSEL = { ...(KSEL || {}), [k]: e.target.value === "" ? null : +e.target.value }; $("#kOther").checked = false; kitEvaluate(); };
$("#kOther").onchange = async (e) => {
  if (e.target.checked && !await ask({ title: "Use other colors?", text: "Not tested: the markers need strong contrast. The bundled background is black and white, so record your own once (step 3), or every scan adds an empty-disc pass (about 20 min).", ok: "Use other colors", kind: "warn" })) e.target.checked = false;
  renderKit();
};
$("#kPlates").onclick = async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.flip) { const V = KV.v[b.dataset.flip]; if (V) { V.flip = !V.flip; kvShow(); } return; }
  const pr = { ...((KIT.setup || {}).printed || {}) };
  if (b.dataset.mark) { pr[b.dataset.mark] = Date.now() / 1000; KIT.setup = await post("/api/setup", { printed: pr }); return renderKit(); }
  if (b.dataset.unprint) { delete pr[b.dataset.unprint]; KIT.setup = await post("/api/setup", { printed: pr }); return renderKit(); }
  const key = b.dataset.print; if (!key) return;
  const p = kitPlate(KIT.kit.plates.find((x) => x.key === key)), H = KIT.heads, petg = p.material === "PETG";
  const used = Object.values(p.roles).map((r) => H[KSEL[r]]).map((h) => `head ${h.head + 1} (${h.name})`).join(" and ");
  if (!await ask({ title: `Print the ${p.name.toLowerCase()}${petg ? " in PETG" : ""}?`,
    text: petg ? `${hm(p.minutes)} with ${used}, PETG settings (255 °C, bed 80 °C). Glue stick on the PEI sheet first: PETG can bond to it too hard. Nothing else on the bed.`
               : `${hm(p.minutes)} with ${used}. PEI sheet on the bed, nothing on it.`, ok: "Print", kind: petg ? "warn" : undefined })) return;
  b.disabled = true;
  try { toast((await post("/api/kit/print", { plate: key, ...KSEL, allow_other: $("#kOther").checked })).msg, 6000); }
  catch (err) { toast("not started: " + err.message, 8000); }
  kitTick();
};
$("#kSkip").onclick = async () => { await post("/api/setup", { skipped: true }); showView("scan"); };
// ---- Install step check (2026-11-22 user): the turntable seen by the camera (server snapshots every 2.5 s while the
// step is open), Raise/Lower bed to bring the disc into view, an override; step 1 done -> the bed goes down for placing
let STRACK = null, strackT = 0, strackBusy = false, kitPrevAll = null;
const INST_ACT = [0, -1e9, "", false];   // [step clicked, click time, action, step 1 (bed down) done]   // the step whose button started the current move (shows "Homing…" / "Moving the bed…")
async function setupTrackTick() {
  const S = (KIT && KIT.setup) || {}, all = KIT && KIT.kit.plates.every((p) => (S.printed || {})[p.key]);
  if (view !== "setup" || !all || S.done || strackBusy || (READY && READY.homing)) return;
  strackBusy = true;
  try { const r = await post("/api/track_snap", {}); if (!r.busy) { STRACK = r; strackT = performance.now(); } } catch {}
  strackBusy = false; renderKit();
}
setInterval(setupTrackTick, 2500);
function renderInstCheck(allPrinted, S) {
  // 2026-11-23 user: "multiple buttons. not clear if im meant to home first or place it in first": one numbered list,
  // ONE button at a time, on the step to do now: (1) bed down (homes first if needed, nothing on the bed), (2-4) the
  // turntable in, (5) the camera check. The camera result shows only once homed (unhomed: nothing to say yet).
  const over = $("#kInstOver").checked, c = markersCheck(STRACK, strackT, false), on = allPrinted && !S.done;
  const pend = performance.now() - INST_ACT[1] < 4000 && !(READY && READY.homing);   // clicked, status not caught up yet
  const homed = !!(READY && READY.homed), homing = !!(READY && READY.homing) || pend, down = atLoad() && !pend;
  // step 1 done: bed all the way down (toolhead front) so the turntable goes in easily (only when step 1 of the setup
  // completes in this session, not every time the app opens on step 2)
  if (kitPrevAll === false && allPrinted && homed && !homing && !down && !(STATUS && ["printing", "paused"].includes(STATUS.print_state)))
    post("/api/load", {}).then(() => toast("bed down: put the turntable in")).catch(() => {});
  if (KIT && KIT.heads !== undefined) kitPrevAll = allPrinted;
  // step 1 stays done once the bed was down (2026-11-23 user: "lower bed to make space reappears after clicking on check
  // turntable, because it puts the bed back up. it shouldnt appear again after its done"); a failed check -> Check again
  if (on && down) INST_ACT[3] = true;
  if (!on) INST_ACT[3] = false;
  const bedDone = INST_ACT[3];
  // the step to do now: 0 = bed down, 4 = check; -1 = nothing (found, the step not open, or the camera still looking)
  const cur = !on || c.ok || homing ? -1 : bedDone ? (c.soft && !down && homed ? -1 : 4) : !homed || !c.soft ? 0 : -1;
  const checked = bedDone && !down && homed && !c.soft;   // a check ran and did not find it
  const busy = !homing ? null : (pend ? INST_ACT[2] === "home-lower" : READY.motion === "homing") ? "Homing…" : "Moving the bed…";
  const btn = (act, label, cls = "") => `<button class="kstepbtn ${cls}" data-act="${act}"${busy ? " disabled" : ""}>${esc(busy || label)}</button>`;
  const steps = [
    [homed ? "Lower the bed to make room." : "Lower the bed to make room. The printer homes first: the nozzle touches the bed centre, so nothing may be on the bed.",
     homed ? btn("lower", "Lower bed", "primary") : btn("home-lower", "Home and lower bed", "primary")],
    ["Take the PEI sheet off: the base slides on it.", ""],
    ["Put the base on the bed's two pins.", ""],
    ["Put the disc on the base, pattern up, so it turns freely.", ""],
    ["Check: the bed comes up and the camera looks for the disc.",
     btn("check", !homed ? "Home and check" : checked ? "Check again" : "Check turntable", "primary")],
  ];
  const doneTo = c.ok ? 5 : bedDone ? 1 : 0;   // bed was down: step 1 done, 2-5 to do now
  $("#kInstSteps").innerHTML = steps.map(([t, b], i) => `<li class="${i < doneTo ? "done" : i === cur || (cur === 4 && i >= 1) ? "cur" : ""}">${esc(t)}${i === cur || (busy && on && !c.ok && i === INST_ACT[0]) ? b : ""}</li>`).join("");
  const showChk = on && homed && !homing && !down;   // the live camera result, once the bed is up and homed
  $("#kInstChecks").classList.toggle("hidden", !(showChk || (on && c.ok))); $("#kInstOverWrap").classList.toggle("hidden", !(on && homed && !c.ok));
  $("#kInstChecks").innerHTML = on ? `<li class="${c.ok ? "ok" : c.soft ? "wait" : "bad"}" title="${esc(c.tip || "")}"><span class="ic">${c.ok ? "&#10003;" : c.soft ? "&hellip;" : "!"}</span><span>${esc(c.label)}</span>`
    + `</li>` : "";   // no button here: the steps above have the one to press
  if (!S.done) $("#kDone").disabled = !allPrinted || !(c.ok || over);
}
$("#kInstOver").onchange = async (e) => {
  if (e.target.checked && !await ask({ title: "Override the check?", text: "Done without the camera seeing the turntable. Scans check it again.", ok: "Override", kind: "warn" })) e.target.checked = false;
  renderKit();
};
$("#kInstSteps").onclick = async (e) => {
  const b = e.target.closest("button[data-act]"); if (!b) return; const act = b.dataset.act;
  const home = act === "check" && !(READY && READY.homed);   // lost homing after step 1: the turntable is in, empty
  if (home && !await ask({ title: "Home first?", text: "The printer is not homed, so it homes first: the nozzle touches the disc centre, so nothing may be on the disc.", ok: "Home and check", kind: "warn" })) return;
  if (act === "home-lower" && !await ask({ title: "Home, then lower the bed?", text: "The nozzle touches the bed centre, so nothing may be on the bed: the PEI sheet or the empty turntable. Then the bed goes all the way down.", ok: "Home and lower", kind: "warn" })) return;
  b.disabled = true; INST_ACT[0] = act === "check" ? 4 : 0; INST_ACT[1] = performance.now(); INST_ACT[2] = act; renderKit();
  try {
    // sheet: homed on whatever surface is there (PEI sheet or turntable): not counted as homed with the turntable
    if (act === "home-lower") { await post("/api/load", { home: true, sheet: true }); toast("homing, then the bed goes down"); }
    else if (act === "lower") { await post("/api/load", {}); toast("the bed goes down"); }
    else if (act === "check") { await post("/api/view", { home }); }
  } catch (err) { INST_ACT[1] = -1e9; toast("not moved: " + err.message, 7000); renderKit(); }
};
$("#kDone").onclick = async () => { KIT.setup = await post("/api/setup", { done: true }); renderKit(); renderBg(); };   // on to step 4 (Camera)
// first start: open the setup until it is done or skipped
// start tab: Setup until it is done or skipped, then Scan
Promise.all([api("/api/setup"), api("/api/printer")]).then(([s, p]) => { PRN = p; if ((!p.configured || (!s.done && !s.skipped)) && !QS.get("view")) showView("setup"); }).catch(() => {});

// ------------------------------------------------------------------ My scans: details toggle; start
if (!QS.get("view")) showView("scan");
// deep links: ?view=scans&scan=<name>[&cmp=<dir>], ?view=jobs
if (QS.get("view")) { showView(QS.get("view")); if (QS.get("scan")) openScan(QS.get("scan")); }
