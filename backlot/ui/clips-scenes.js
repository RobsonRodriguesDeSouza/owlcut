// Clips · Local engine · "I'll choose the scenes": a player (YouTube embed or the picked file)
// and a list of scenes the user marks. Only those scenes are downloaded, transcribed and rendered.

import { el } from "/ui/lib.js";

const $ = (id) => document.getElementById(id);

let ctx = null;          // () => {active, kind: "yt"|"file"|null, videoId, file}
let key = "";            // what the player currently shows
let yt = null;           // YT.Player
let ytReady = false;
let pending = null;      // start marked, end not yet
let stopTimer = null;
let limits = { min: 1, max: 90, count: 20 };
export const scenes = [];  // [{start, end, title}]

export function fmt1(s) {
  if (s == null || !Number.isFinite(+s)) return "";
  const t = Math.max(0, Math.round(+s * 10) / 10);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = (t % 60).toFixed(1).padStart(4, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

export function parseTime(v) {
  v = String(v || "").trim().replace(",", ".");
  if (!v) return null;
  if (/^\d+(\.\d+)?$/.test(v)) return +v;
  const parts = v.split(":");
  if (parts.length > 3 || parts.some((p) => !/^\d+(\.\d+)?$/.test(p))) return null;
  return parts.reduce((acc, p) => acc * 60 + +p, 0);
}

function loadYT() {
  if (window.YT && window.YT.Player) return Promise.resolve();
  return new Promise((resolve) => {
    const prev = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = () => { if (prev) prev(); resolve(); };
    document.head.append(el("script", { src: "https://www.youtube.com/iframe_api" }));
  });
}

function now() {
  if (yt && ytReady) return yt.getCurrentTime();
  const v = $("scVideo");
  return v && !v.hidden ? v.currentTime : null;
}

function seekPlay(start, end) {
  clearInterval(stopTimer);
  const v = $("scVideo");
  if (yt && ytReady) { yt.seekTo(start, true); yt.playVideo(); }
  else if (!v.hidden) { v.currentTime = start; v.play().catch(() => {}); }
  else return;
  if (end == null) return;
  stopTimer = setInterval(() => {
    const t = now();
    if (t == null) return clearInterval(stopTimer);
    if (t >= end) {
      if (yt && ytReady) yt.pauseVideo(); else v.pause();
      clearInterval(stopTimer);
    }
  }, 100);
}

function pause() {
  clearInterval(stopTimer);
  try { if (yt && ytReady) yt.pauseVideo(); } catch { /* not ready */ }
  const v = $("scVideo");
  if (v && !v.hidden) v.pause();
}

function destroy() {
  pause();
  try { if (yt) yt.destroy(); } catch { /* gone */ }
  yt = null;
  ytReady = false;
  const v = $("scVideo");
  if (v.src) { URL.revokeObjectURL(v.src); v.removeAttribute("src"); v.load(); }
  v.hidden = true;
  $("scYT").replaceChildren();
}

async function build(c) {
  destroy();
  $("scError").textContent = "";
  $("scEmpty").hidden = !!c.kind;
  if (c.kind === "file") {
    const v = $("scVideo");
    v.src = URL.createObjectURL(c.file);
    v.hidden = false;
  } else if (c.kind === "yt") {
    await loadYT();
    if (key !== `yt:${c.videoId}`) return;            // changed meanwhile
    const holder = el("div", { id: "scYTPlayer" });
    $("scYT").append(holder);
    yt = new YT.Player("scYTPlayer", {
      videoId: c.videoId,
      playerVars: { rel: 0, modestbranding: 1, playsinline: 1 },
      events: {
        onReady: () => { ytReady = true; },
        onError: (ev) => {
          $("scError").textContent = [101, 150].includes(ev.data)
            ? "This video can't be played embedded. Type the start and end of each scene by hand — cutting still works."
            : "The player failed to load this video. You can still type the times by hand.";
        },
      },
    });
  }
}

export function sync() {
  if (!ctx) return;
  const c = ctx();
  $("scenesField").hidden = !c.active;
  if (!c.active) { pause(); return; }
  const k = c.kind === "file" && c.file ? `file:${c.file.name}:${c.file.size}` : c.kind === "yt" && c.videoId ? `yt:${c.videoId}` : "";
  if (k !== key) {
    key = k;
    build(k ? c : { kind: null });
  }
}

function changed() {
  render();
  form().dispatchEvent(new Event("change", { bubbles: true }));   // refresh the summary
}
const form = () => $("form");

function markStart() {
  const t = now();
  $("scError").textContent = "";
  if (t == null) { $("scError").textContent = "Open the video first (read the link or pick the file)."; return; }
  pending = t;
  render();
}

function markEnd() {
  const t = now();
  $("scError").textContent = "";
  if (t == null) { $("scError").textContent = "Open the video first (read the link or pick the file)."; return; }
  if (pending == null) { $("scError").textContent = "Press Mark start at the beginning of the scene first."; return; }
  if (t - pending < limits.min) { $("scError").textContent = `A scene needs at least ${limits.min} s — play a bit further.`; return; }
  if (scenes.length >= limits.count) { $("scError").textContent = `Up to ${limits.count} scenes.`; return; }
  const end = Math.min(t, pending + limits.max);
  if (t - pending > limits.max) $("scError").textContent = `Scenes are up to ${limits.max} s — the end was moved to ${fmt1(end)}.`;
  scenes.push({ start: Math.round(pending * 10) / 10, end: Math.round(end * 10) / 10, title: "" });
  pending = null;
  changed();
}

function timeInput(s, field) {
  const inp = el("input", { type: "text", inputmode: "decimal", class: "sc-t mono", value: fmt1(s[field]), "aria-label": field === "start" ? "Start" : "End" });
  inp.addEventListener("change", () => {
    const v = parseTime(inp.value);
    if (v == null) { inp.value = fmt1(s[field]); return; }
    s[field] = Math.round(v * 10) / 10;
    changed();
  });
  return inp;
}

function nudge(s, field, d) {
  return el("button", { type: "button", class: "btn small ghost sc-nudge", title: `${d > 0 ? "+" : "−"}0.5 s`,
    onclick: () => { s[field] = Math.max(0, Math.round((s[field] + d) * 10) / 10); changed(); } }, d > 0 ? "+" : "−");
}

function render() {
  const st = $("scState");
  st.textContent = pending != null
    ? `Start marked at ${fmt1(pending)} — play to the end of the scene and press Mark end.`
    : scenes.length ? `${scenes.length} ${scenes.length === 1 ? "scene" : "scenes"} · ${fmt1(scenes.reduce((a, s) => a + Math.max(0, s.end - s.start), 0))} in total`
      : "No scenes yet: play the video, press Mark start, then Mark end.";
  $("scStart").classList.toggle("primary", pending == null);
  $("scEnd").classList.toggle("primary", pending != null);
  const list = $("scList");
  list.innerHTML = "";
  scenes.forEach((s, i) => {
    const len = s.end - s.start;
    const bad = !(len >= limits.min && len <= limits.max);
    const title = el("input", { type: "text", class: "sc-title", maxlength: "80", value: s.title, placeholder: "Hook title (optional) — e.g. Nobody saw this coming", "aria-label": `Scene ${i + 1} title` });
    title.addEventListener("input", () => { s.title = title.value; });
    const move = (d) => { const j = i + d; if (j < 0 || j >= scenes.length) return; [scenes[i], scenes[j]] = [scenes[j], scenes[i]]; changed(); };
    list.append(el("li", { class: `sc-row${bad ? " bad" : ""}` },
      el("span", { class: "sc-n" }, String(i + 1)),
      el("div", { class: "sc-main" },
        title,
        el("div", { class: "sc-times" },
          nudge(s, "start", -0.5), timeInput(s, "start"), nudge(s, "start", 0.5),
          el("span", { class: "sc-arrow" }, "→"),
          nudge(s, "end", -0.5), timeInput(s, "end"), nudge(s, "end", 0.5),
          el("span", { class: `sc-len${bad ? " err" : ""}` }, bad ? `${len.toFixed(1)} s — use ${limits.min}–${limits.max} s` : `${len.toFixed(1)} s`))),
      el("div", { class: "sc-act" },
        el("button", { type: "button", class: "btn small", onclick: () => seekPlay(s.start, s.end) }, "▶ Play"),
        el("button", { type: "button", class: "btn small ghost", title: "Move up", "aria-label": "Move up", disabled: i === 0 ? "" : null, onclick: () => move(-1) }, "▲"),
        el("button", { type: "button", class: "btn small ghost", title: "Move down", "aria-label": "Move down", disabled: i === scenes.length - 1 ? "" : null, onclick: () => move(1) }, "▼"),
        el("button", { type: "button", class: "btn small ghost", title: "Remove", "aria-label": "Remove scene", onclick: () => { scenes.splice(i, 1); changed(); } }, "✕"))));
  });
}

/** Problems that block "Cut these scenes", as a sentence (or ""). */
export function problem() {
  if (!scenes.length) return "Mark at least one scene (Mark start, then Mark end).";
  const i = scenes.findIndex((s) => !(s.end - s.start >= limits.min && s.end - s.start <= limits.max));
  return i >= 0 ? `Scene ${i + 1} must be ${limits.min}–${limits.max} s long.` : "";
}

export function payload() {
  return scenes.map((s) => ({ start: s.start, end: s.end, title: (s.title || "").trim() }));
}

export function initScenes(getCtx, opts) {
  ctx = getCtx;
  if (opts) limits = { min: opts.scene_min || 1, max: opts.scene_max || 90, count: opts.scenes_max || 20 };
  $("scStart").addEventListener("click", markStart);
  $("scEnd").addEventListener("click", markEnd);
  setInterval(() => {                                     // the time readout under the player
    const t = $("scenesField").hidden ? null : now();
    $("scNow").textContent = t == null ? "–:––" : fmt1(t);
  }, 200);
  render();
  sync();
}
