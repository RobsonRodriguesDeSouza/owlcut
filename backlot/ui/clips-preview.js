// Clips · Local engine · a live still of how a clip will look (framing, zoom, captions, hook, watermark).
// The server lays it out with the same filters as the real render; nothing is saved.

import { el } from "/ui/lib.js";

const $ = (id) => document.getElementById(id);
let ctx = null;          // () => {kind: "file"|"yt"|null, file, videoId, manual, hookText, form}
let frame = null;        // data URL of the frame in use (file sources)
let frameKey = "";
let seq = 0;
let timer = null;
let lastUrl = null;

/** A JPEG data URL of a video frame, at most 1280 px wide. */
function grab(video) {
  if (!video || !video.videoWidth) return null;
  const k = Math.min(1, 1280 / video.videoWidth);
  const c = el("canvas", { width: Math.round(video.videoWidth * k), height: Math.round(video.videoHeight * k) });
  try {
    c.getContext("2d").drawImage(video, 0, 0, c.width, c.height);
    return c.toDataURL("image/jpeg", 0.85);
  } catch { return null; }
}

/** A frame from a picked file without the player: a hidden video seeked to ~20 % (at most 1 min in). */
function frameFromFile(file) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const v = el("video", { muted: "", preload: "auto", playsinline: "" });
    v.muted = true;
    const done = (val) => { URL.revokeObjectURL(url); v.removeAttribute("src"); v.load(); resolve(val); };
    const t = setTimeout(() => done(null), 15000);
    v.addEventListener("loadedmetadata", () => { v.currentTime = Math.min(60, (v.duration || 10) * 0.2); }, { once: true });
    v.addEventListener("seeked", () => { clearTimeout(t); done(grab(v)); }, { once: true });
    v.addEventListener("error", () => { clearTimeout(t); done(null); }, { once: true });
    v.src = url;
  });
}

function player() {
  const v = $("scVideo");
  return v && !v.hidden && v.videoWidth ? v : null;
}

async function ensureFrame(c) {
  const key = c.kind === "file" && c.file ? `${c.file.name}:${c.file.size}` : "";
  if (key === frameKey) return;
  frameKey = key;
  frame = key ? await frameFromFile(c.file) : null;
}

async function refresh() {
  if (!ctx) return;
  const c = ctx();
  const my = ++seq;
  $("lpBusy").hidden = false;
  try {
    await ensureFrame(c);
    const f = c.form;
    const body = { framing: f.framing, zoom: f.zoom, captions: f.captions, accent: f.accent, hook: f.hook,
      hook_text: c.manual ? (c.hookText || "Nobody saw this coming") : "" };
    if (c.kind === "file" && frame) body.image = frame;
    else if (c.kind === "yt" && c.videoId) body.video_id = c.videoId;
    const r = await fetch("/api/quickclips/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
    const blob = await r.blob();
    if (my !== seq) return;
    if (lastUrl) URL.revokeObjectURL(lastUrl);
    lastUrl = URL.createObjectURL(blob);
    $("lpImg").src = lastUrl;
    const src = c.kind === "file" && frame ? "A frame of your video."
      : c.kind === "yt" ? "Your video's YouTube thumbnail."
        : "Example picture — pick your video to see it here.";
    const cap = f.captions === "none" ? "" : " The caption words are a sample.";
    const hook = c.manual && f.hook !== "none" ? (c.hookText ? " Hook: your first scene title." : " Hook text is a sample — type a scene title.") : "";
    $("lpNote").textContent = src + cap + hook;
    $("lpFrame").hidden = !(c.kind === "file" && c.manual);
  } catch (e) {
    if (my === seq) $("lpNote").textContent = `Preview unavailable: ${e.message}`;
  } finally {
    if (my === seq) $("lpBusy").hidden = true;
  }
}

/** Ask for a new preview soon (changes come in bursts while typing or clicking). */
export function schedule(ms = 250) {
  clearTimeout(timer);
  timer = setTimeout(refresh, ms);
}

export function initPreview(getCtx) {
  ctx = getCtx;
  $("lpFrame").addEventListener("click", () => {
    const v = player();
    const f = grab(v);
    if (!f) { $("lpNote").textContent = "Play the video above to the moment you want, then press this again."; return; }
    frame = f;
    schedule(0);
  });
  // pausing the scene player on a moment shows that moment
  const v = $("scVideo");
  if (v) v.addEventListener("pause", () => { const f = grab(v); if (f) { frame = f; schedule(0); } });
  schedule(0);
}
