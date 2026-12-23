// /publish — "Saved in OwlCutVideos": every production in the output folder; pick a video,
// write the post text per network, copy it, download the video and mark it as posted.

import { el, getJSON } from "/ui/lib.js";

const $ = (id) => document.getElementById(id);
const KIND = { clips: "Clips", ranking: "Ranking", video: "AI video" };
const HOW = {
  tiktok: "By hand: Copy caption + download → AirDrop the video to your phone (Downloads folder → Share → AirDrop) → in TikTok tap +, pick it, paste the caption.",
  reels: "By hand: Copy caption + download → AirDrop the video to your phone → in Instagram + → Reel, pick it, paste the caption.",
  shorts: "YouTube: on studio.youtube.com → Create → Upload (a vertical video under 60 s becomes a Short), paste title and description.",
};
let toast = () => {};
let current = null;   // post state of the open video
let platform = null;

const enc = encodeURIComponent;
const mb = (n) => `${(n / 1e6).toFixed(1)} MB`;

async function send(method, url, body) {
  const res = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && data.detail) || `HTTP ${res.status}`);
  return data;
}

function counter(len, max) {
  return el("span", { class: `count${len > max ? " over" : len > max * 0.9 ? " near" : ""}` }, `${len}/${max}`);
}

function postText(e) {
  return [e.caption.trim(), e.hashtags.join(" ")].filter(Boolean).join("\n\n");
}

async function copy(text, what) {
  try { await navigator.clipboard.writeText(text); toast(`${what} copied`); }
  catch { toast("Couldn't copy — select the text and copy it by hand."); }
}

// ------------------------------------------------------------------ list
export async function renderSaved(toastFn) {
  toast = toastFn || toast;
  $("savedRefresh").onclick = () => renderSaved();
  const data = await getJSON("/api/saved");
  const list = $("saved");
  list.innerHTML = "";
  const prods = data.productions || [];
  const total = prods.reduce((n, p) => n + p.videos.length, 0);
  $("savedCount").textContent = prods.length ? `${prods.length} productions · ${total} videos` : "";
  $("savedRoot").textContent = `Folder: ${data.root}`;
  $("savedEmpty").hidden = prods.length > 0;
  for (const p of prods) {
    const grid = el("div", { class: "saved-grid" });
    for (const v of p.videos) grid.append(videoCard(v));
    const posted = p.videos.filter((v) => v.posted.length).length;
    list.append(el("section", { class: "saved-prod" },
      el("div", { class: "saved-prod-head" },
        el("span", { class: `chip kind-${p.kind}` }, KIND[p.kind] || p.category),
        el("h3", {}, p.title),
        p.date ? el("span", { class: "when" }, p.date) : null,
        el("span", { class: "when" }, `${posted}/${p.videos.length} posted`),
        el("button", { class: "btn small", type: "button", style: "margin-left:auto",
          onclick: () => send("POST", "/api/saved/reveal", { path: p.videos[0].path }).catch((e) => toast(e.message)) }, "Show in Finder")),
      grid));
  }
}

function videoCard(v) {
  const badges = el("div", { class: "saved-badges" },
    ...v.posted.map((p) => el("span", { class: "chip posted-chip" }, `✓ ${{ tiktok: "TikTok", reels: "Reels", shorts: "Shorts" }[p] || p}`)));
  return el("button", { type: "button", class: `saved-card${v.posted.length ? " done" : ""}`, onclick: () => openPost(v.path),
    title: v.name },
    el("div", { class: "saved-thumb" }, el("img", { src: `/api/saved/thumb?path=${enc(v.path)}`, alt: "", loading: "lazy",
      onerror: (e) => { e.target.replaceWith(el("span", { class: "lp-txt" }, "No preview")); } })),
    el("div", { class: "saved-meta" }, el("b", {}, v.label), el("span", { class: "mono" }, mb(v.size)), badges));
}

// ------------------------------------------------------------------ post dialog
let tiktok = null;    // connection status (Settings → Social accounts)

async function openPost(path) {
  try {
    [current, tiktok] = await Promise.all([
      getJSON(`/api/saved/post?path=${enc(path)}`),
      getJSON("/api/social/tiktok").catch(() => null),
    ]);
  } catch (e) { toast(e.message); return; }
  const dlg = $("postDlg");
  $("pdTitle").textContent = current.label;
  $("pdSub").textContent = `${current.name} · ${mb(current.size)}`;
  const vid = $("pdVideo");
  vid.poster = `/api/saved/thumb?path=${enc(path)}`;
  vid.src = `/api/saved/video?path=${enc(path)}`;
  const saved = (() => { try { return localStorage.getItem("backlot.pub.platform"); } catch { return null; } })();
  platform = current.platforms.includes(saved) ? saved : current.platforms[0];
  const tabs = $("pdTabs");
  tabs.innerHTML = "";
  for (const p of current.platforms) {
    const r = el("input", { type: "radio", name: "pdPlatform", value: p });
    r.checked = p === platform;
    r.addEventListener("change", () => {
      flush();
      platform = p;
      try { localStorage.setItem("backlot.pub.platform", p); } catch { /* storage blocked */ }
      paintPost();
    });
    const done = current.posts[p].posted ? " ✓" : "";
    tabs.append(el("label", {}, r, current.labels[p] + done));
  }
  hookEdit = null;
  paintCaps();
  paintHooks();
  $("pdClose").onclick = () => dlg.close();
  dlg.onclose = () => { flush(); vid.pause(); vid.removeAttribute("src"); vid.load(); renderSaved().catch(() => {}); };
  paintPost();
  if (!dlg.open) dlg.showModal();
}

// burned-in captions that don't match the speech: render the clip again without them
function paintCaps() {
  const box = $("pdCaps");
  const c = current.captions;
  box.innerHTML = "";
  box.hidden = !(c && c.has_captions);
  if (box.hidden) return;
  const btn = el("button", { type: "button", class: "btn small" }, "Remove captions");
  const note = el("p", { class: "help" }, "Captions got the words wrong? Makes this clip again without them — the hook title and watermark stay.");
  btn.onclick = async () => {
    if (!confirm("Make this clip again without captions? It replaces the current video (takes about a minute).")) return;
    const path = current.path;
    btn.disabled = true;
    btn.textContent = "Removing captions…";
    note.textContent = c.source === "youtube" ? "Getting this part from YouTube again and rendering — about a minute."
      : "Rendering again from your original file — about a minute.";
    try {
      const st = await send("POST", "/api/saved/remove-captions", { path });
      if (current.path !== path) return;
      newVideo(st);
      toast("Captions removed — this is the new video");
    } catch (e) {
      btn.disabled = false;
      btn.textContent = "Remove captions";
      note.textContent = e.message;
    }
  };
  box.append(btn, note);
}

// after a clip was rendered again: show the new file (the browser would keep the cached one)
function newVideo(st) {
  current = { ...current, ...st };
  const vid = $("pdVideo");
  const bust = `&t=${Date.now()}`;
  vid.poster = `/api/saved/thumb?path=${enc(current.path)}${bust}`;
  vid.src = `/api/saved/video?path=${enc(current.path)}${bust}`;
  $("pdSub").textContent = `${current.name} · ${mb(current.size)}`;
  paintCaps();
  paintHooks();
}

const clock = (s) => `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}`;
let hookBusy = "";      // the path being analysed or rendered
let hookEngines = null; // {ollama: "gemma4:12b" | null, claude: bool}
const engineKey = "backlot.hookEngine";
function hookEngine() {
  let v = null;
  try { v = localStorage.getItem(engineKey); } catch { /* storage blocked */ }
  if (!hookEngines) return v || "auto";
  if (v === "claude" && hookEngines.claude) return "claude";
  if (v === "ollama" && hookEngines.ollama) return "ollama";
  return hookEngines.ollama ? "ollama" : hookEngines.claude ? "claude" : "auto";
}

// Local (Ollama, free) or Claude (sharper, uses the Claude plan)
function enginePicker(disabled) {
  const e = hookEngines;
  if (!e || !(e.ollama && e.claude)) {
    return el("p", { class: "help ph-engine-note" }, !e ? "" : e.ollama ? `Written on this Mac by ${e.ollama} — free.`
      : e.claude ? "Written by Claude (uses your Claude plan). Install Ollama to write them on this Mac for free."
      : "Neither Ollama nor Claude Code was found on this Mac.");
  }
  const cur = hookEngine();
  const seg = el("div", { class: "seg compact ph-engine", role: "radiogroup", "aria-label": "Who writes the hooks" });
  for (const [val, label, tip] of [["ollama", "Local · free", "On this Mac — no cost, about a minute"],
    ["claude", "Claude · sharper", "Claude Code — better ideas, uses your Claude plan"]]) {
    const r = el("input", { type: "radio", name: "phEngine", value: val, disabled: disabled ? "" : null });
    r.checked = cur === val;
    r.addEventListener("change", () => { try { localStorage.setItem(engineKey, val); } catch { /* blocked */ } });
    seg.append(el("label", { title: tip }, r, label));
  }
  return seg;
}

// Hook ideas: OwlCut listens to the clip (speech + loudness) and Claude writes an analysis and 3 hooks
function paintHooks() {
  const box = $("pdHooks");
  const ideas = current.hook_ideas;
  const caps = current.captions;               // set for Local-engine clips: the hook can go on the video
  const onVideo = caps && caps.hook;
  const burned = !!(caps && caps.hook_burned);   // an older clip: its hook is part of the picture
  box.innerHTML = "";
  const head = el("div", { class: "ph-head" }, el("strong", {}, "Hook ideas"),
    onVideo ? el("span", { class: "ph-now" }, burned ? "On the video: " : "Hook: ", el("b", {}, `“${caps.hook}”`)) : null);
  box.append(head);
  const status = el("p", { class: "help ph-status", role: "status" });
  // the player shows the clean clip; the hook is drawn on the file that gets posted
  const pendingNote = onVideo && !burned
    ? "The player shows the clip without the hook — it's added to the video when you download it, send it to TikTok or show it in Finder." : "";
  const busy = hookBusy === current.path;
  if (!hookEngines) {
    getJSON("/api/saved/hook-engines").then((e) => { hookEngines = e; if (current && !hookBusy) paintHooks(); }).catch(() => {});
  }

  const analyse = async (fresh) => {
    const path = current.path;
    hookBusy = path;
    paintHooks();
    try {
      const res = await send("POST", "/api/saved/hook-ideas", { path, fresh, engine: hookEngine() });
      if (current.path !== path) return;
      current.hook_ideas = res;
    } catch (e) {
      if (current.path === path) { hookBusy = ""; paintHooks(); $("pdHooks").querySelector(".ph-status").textContent = e.message; }
      return;
    }
    hookBusy = "";
    paintHooks();
  };

  const putOnVideo = async (text, btn, look = null) => {
    if (burned && !confirm(`${text ? "Change" : "Remove"} the hook? This clip was made before hooks were added at publish time, `
      + "so it's rendered again once, clean, from your original video (about a minute). After that, hooks on it are instant.")) return;
    const path = current.path;
    hookBusy = path;
    if (hookEdit) hookEdit.error = "";
    box.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    btn.textContent = burned ? (text ? "Rendering…" : "Removing…") : "Saving…";
    status.textContent = !burned ? "" : caps.source === "youtube" ? "Getting this part from YouTube again and rendering — about a minute."
      : "Rendering again from your original file — about a minute (only this once).";
    try {
      const st = await send("POST", "/api/saved/set-hook", { path, text, look });
      hookBusy = "";
      if (hookEdit && hookEdit.path === path) hookEdit = null;
      if (current.path !== path) return;
      if (burned) newVideo(st);
      else { current = { ...current, ...st }; paintCaps(); paintHooks(); }
      toast(!text ? "Hook removed" : burned ? "Hook saved — the clip is clean now; the hook is added when you publish"
        : "Hook saved — it's added to the video when you download it or send it to TikTok");
    } catch (e) {
      hookBusy = "";
      if (current.path !== path) return;
      if (hookEdit && hookEdit.path === path) hookEdit.error = e.message;   // kept: the preview clears the status line
      paintHooks();
      $("pdHooks").querySelector(".ph-status").textContent = hookEdit ? "" : e.message;
    }
  };

  if (hookEdit && hookEdit.path === current.path && caps) {
    box.append(hookEditor(caps, status, putOnVideo, busy), status);
    return;
  }
  const edit = (text) => { hookEdit = { path: current.path, text, look: { ...(caps.look || {}) } }; paintHooks(); };

  if (!ideas) {
    const btn = el("button", { type: "button", class: "btn small primary", onclick: () => analyse(false) },
      busy ? "Listening to the clip…" : "✦ Analyse and suggest 3 hooks");
    btn.disabled = busy;
    status.textContent = busy ? (hookEngine() === "claude" ? "Transcribing the speech, measuring the sound and writing the hooks — about 30 seconds."
      : "Transcribing the speech, measuring the sound and writing the hooks on this Mac — about a minute.")
      : "Listens to the speech and the sound of this clip, scores its first seconds and writes 3 hooks with different angles.";
    box.append(enginePicker(busy), btn, status);
    if (!busy && pendingNote) status.textContent = pendingNote;
    if (caps && !busy) {
      box.append(el("div", { class: "ph-foot" },
        el("button", { type: "button", class: "btn small", onclick: () => edit(onVideo ? caps.hook : "") }, onVideo ? "✎ Edit the hook" : "✎ Write my own hook"),
        onVideo ? el("button", { type: "button", class: "btn small ghost", onclick: (ev) => putOnVideo("", ev.currentTarget) }, "Remove the hook") : null));
    }
    return;
  }

  const a = ideas;
  const score = Math.max(1, Math.min(10, a.opening_score || 0));
  const vid = $("pdVideo");
  const at = a.best_moment && Number.isFinite(+a.best_moment.at) ? +a.best_moment.at : null;
  box.append(el("div", { class: "ph-analysis" },
    el("p", { class: "ph-sum" }, a.summary || ""),
    el("div", { class: "ph-row" },
      el("span", { class: `ph-score ${score >= 7 ? "good" : score >= 4 ? "mid" : "low"}` }, `${score}/10`),
      el("span", {}, el("b", {}, "First 3 seconds: "), a.opening || "")),
    at != null ? el("div", { class: "ph-row" },
      el("button", { type: "button", class: "btn small ghost ph-at", title: "Play from here",
        onclick: () => { vid.currentTime = at; vid.play().catch(() => {}); } }, `▶ ${clock(at)}`),
      el("span", {}, el("b", {}, "Best moment: "), a.best_moment.why || "")) : null,
    (a.tips || []).length ? el("ul", { class: "ph-tips" }, ...a.tips.map((t) => el("li", {}, t))) : null));

  const list = el("div", { class: "ph-list" });
  for (const h of a.hooks || []) {
    const isOn = onVideo && caps.hook === h.text;
    const actions = el("div", { class: "ph-act" });
    if (caps) {
      const put = el("button", { type: "button", class: "btn small primary", disabled: isOn || busy ? "" : null,
        onclick: () => edit(h.text) }, isOn ? (burned ? "On the video ✓" : "Chosen ✓") : "Use this hook…");
      actions.append(put);
    }
    actions.append(
      el("button", { type: "button", class: "btn small", onclick: () => {
        const cap = $("pdC");
        if (!cap || cap.value.startsWith(h.text)) return;
        cap.value = cap.value.trim() ? `${h.text}\n\n${cap.value.trim()}` : h.text;
        cap.dispatchEvent(new Event("input"));
        toast("Added as the first line of the caption");
      } }, "Add to caption"),
      el("button", { type: "button", class: "btn small ghost", onclick: () => copy(h.text, "Hook") }, "Copy"));
    list.append(el("article", { class: `ph-card${isOn ? " on" : ""}` },
      el("span", { class: "ph-angle" }, h.angle || "hook"),
      el("p", { class: "ph-text" }, h.text),
      el("p", { class: "ph-why" }, h.why || ""),
      actions));
  }
  box.append(list);
  const foot = el("div", { class: "ph-foot" },
    el("button", { type: "button", class: "btn small ghost", disabled: busy ? "" : null, onclick: () => analyse(true) }, busy ? "Working…" : "↻ New ideas"),
    enginePicker(busy));
  if (a.engine) head.append(el("span", { class: "ph-by" }, `by ${a.engine}`));
  if (caps) foot.append(el("button", { type: "button", class: "btn small ghost", disabled: busy ? "" : null,
    onclick: () => edit(onVideo ? caps.hook : "") }, onVideo ? "✎ Edit the hook" : "✎ Write my own"));
  if (onVideo) foot.append(el("button", { type: "button", class: "btn small ghost", disabled: busy ? "" : null,
    onclick: (ev) => putOnVideo("", ev.currentTarget) }, "Remove the hook"));
  if (!caps) status.textContent = "This video wasn't made with the Local engine, so the hook can't be burned in — add it in the app's text tool, or to the caption.";
  else if (pendingNote) status.textContent = pendingNote;
  box.append(foot, status);
}

let hookEdit = null;     // {path, text, look} while the hook editor is open
let pvSeq = 0;

// Hook editor: text, background, colour, font and position, with a still of the clip that follows each change
function hookEditor(caps, status, putOnVideo, busy) {
  const o = current.hook_options || { kinds: [], fonts: [], positions: [], colors: [] };
  const ed = hookEdit;
  const look = ed.look;
  look.kind = look.kind || "box";
  look.font = look.font || "Arial Black";
  look.position = look.position || "auto";
  look.color = look.color || (o.colors || [])[0] || "#FFD400";
  const img = el("img", { alt: "Preview of the hook on the clip" });
  const spin = el("span", { class: "ph-pv-busy" }, "Drawing…");
  const pv = el("div", { class: "ph-pv" }, img, spin);
  let timer = null;
  const refresh = (ms = 250) => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const seq = ++pvSeq;
      spin.hidden = false;
      try {
        const r = await fetch("/api/saved/hook-preview", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: ed.path, text: ed.text, look }) });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
        const blob = await r.blob();
        if (seq !== pvSeq) return;
        if (img.src) URL.revokeObjectURL(img.src);
        img.src = URL.createObjectURL(blob);
        status.textContent = caps.hook_stays && caps.hook ? "The hook on the video now stays the whole clip, so it shows under the preview." : "";
      } catch (e) { if (seq === pvSeq) status.textContent = e.message; }
      finally { if (seq === pvSeq) spin.hidden = true; }
    }, ms);
  };
  const segOf = (name, items, cur, onPick) => {
    const g = el("div", { class: "seg compact ph-seg", role: "radiogroup" });
    for (const it of items) {
      const r = el("input", { type: "radio", name, value: it.value });
      r.checked = it.value === cur;
      r.addEventListener("change", () => onPick(it.value));
      g.append(el("label", {}, r, it.label));
    }
    return g;
  };
  const text = el("input", { type: "text", maxlength: "80", value: ed.text, placeholder: "Type the hook", "aria-label": "Hook text" });
  text.addEventListener("input", () => { ed.text = text.value; refresh(450); go.disabled = !text.value.trim(); });
  const swatches = el("div", { class: "ph-sw" }, ...(o.colors || []).map((c) => {
    const b = el("button", { type: "button", class: `ph-swatch${c === look.color ? " on" : ""}`, title: c, "aria-label": `Colour ${c}`,
      style: `background:${c}`, onclick: () => {
        look.color = c;
        swatches.querySelectorAll(".ph-swatch").forEach((x) => x.classList.toggle("on", x === b));
        refresh();
      } });
    return b;
  }));
  const colorRow = el("div", { class: "ph-field" }, el("span", {}, "Colour"), swatches);
  const showColor = () => { colorRow.hidden = !["accent", "color"].includes(look.kind); };
  showColor();
  const font = el("select", { class: "ph-font", "aria-label": "Font" },
    ...(o.fonts || []).map((f) => el("option", { value: f, style: `font-family:'${f}'` }, f)));
  font.value = look.font;
  font.style.fontFamily = `'${look.font}'`;
  font.addEventListener("change", () => { look.font = font.value; font.style.fontFamily = `'${font.value}'`; refresh(); });
  const go = el("button", { type: "button", class: "btn small primary", disabled: busy || !ed.text.trim() ? "" : null,
    onclick: (ev) => putOnVideo(ed.text.trim(), ev.currentTarget, { ...look }) }, caps.hook_burned ? "Put on video" : "Save hook");
  const cancel = el("button", { type: "button", class: "btn small ghost", disabled: busy ? "" : null,
    onclick: () => { hookEdit = null; pvSeq++; paintHooks(); } }, "Cancel");
  refresh(0);
  return el("div", { class: "ph-editor" },
    el("div", { class: "ph-head" }, el("strong", {}, caps.hook ? "Edit the hook" : "Hook on the video")),
    el("div", { class: "ph-ed-grid" }, pv,
      el("div", { class: "ph-ed-fields" },
        el("div", { class: "ph-field" }, el("span", {}, "Text"), text),
        el("div", { class: "ph-field" }, el("span", {}, "Background"),
          segOf("phKind", o.kinds || [], look.kind, (v) => { look.kind = v; showColor(); refresh(); })),
        colorRow,
        el("div", { class: "ph-field" }, el("span", {}, "Font"), font),
        el("div", { class: "ph-field" }, el("span", {}, "Position"),
          segOf("phPos", o.positions || [], look.position, (v) => { look.position = v; refresh(); })),
        el("p", { class: "help ph-ed-note" }, (caps.has_captions
          ? "Shows for the first 3 seconds. " : "With no captions it stays on screen the whole clip. ")
          + (caps.hook_burned
            ? "This clip was made before hooks were added at publish time: saving renders it again once, clean, from your original video (about a minute)."
            : "It's added when you download the video or send it to TikTok — the saved clip stays clean, so you can change it any time.")),
        ed.error ? el("p", { class: "ph-err", role: "alert" }, ed.error) : null,
        el("div", { class: "ph-act" }, go, cancel))));
}

// a hook that is drawn on when the video is downloaded or sent (takes a few seconds the first time)
const hookPending = () => !!(current && current.captions && current.captions.hook && !current.captions.hook_burned);

let saveTimer = null;
async function save(patch, quiet = true, p = platform) {
  try {
    current.posts[p] = await send("PUT", "/api/saved/post", { path: current.path, platform: p, ...patch });
    if (!quiet) toast("Saved");
    return true;
  } catch (e) { toast(e.message); return false; }
}

function paintPost() {
  const e = current.posts[platform];
  const lim = current.limits[platform];
  const fields = $("pdFields");
  fields.innerHTML = "";
  let titleIn = null;
  if (lim.title) {
    titleIn = el("input", { type: "text", maxlength: String(lim.title), value: e.title || "", id: "pdT" });
    const c = el("span", {}, counter(titleIn.value.length, lim.title));
    titleIn.addEventListener("input", () => { c.replaceChildren(counter(titleIn.value.length, lim.title)); queue({ title: titleIn.value }); });
    fields.append(el("div", { class: "field" }, el("label", { for: "pdT" }, "Title ", c), titleIn));
  }
  const cap = el("textarea", { id: "pdC", rows: "5" });
  cap.value = e.caption || "";
  const cc = el("span", {}, counter(cap.value.length, lim.caption));
  cap.addEventListener("input", () => { cc.replaceChildren(counter(cap.value.length, lim.caption)); queue({ caption: cap.value }); });
  // a question at the end gets people commenting
  const addQ = (q) => {
    if (cap.value.includes(q)) return;
    cap.value = cap.value.trim() ? `${cap.value.trimEnd()}\n\n${q}` : q;
    cc.replaceChildren(counter(cap.value.length, lim.caption));
    queue({ caption: cap.value });
  };
  const qs = (current.defaults && current.defaults.questions) || [];
  // TikTok connected: the inbox upload carries only the video, so this text is for pasting on the phone
  const tkInbox = platform === "tiktok" && tiktok && tiktok.connected;
  fields.append(el("div", { class: "field" }, el("label", { for: "pdC" }, platform === "shorts" ? "Description " : tkInbox ? "Text to paste on your phone " : "Caption ", cc),
    tkInbox ? el("p", { class: "help pd-paste" }, "TikTok doesn't receive this text with the video — it's copied when you press Send to TikTok, ready to paste in the app.") : null,
    cap,
    qs.length ? el("div", { class: "pd-qs" }, el("span", {}, "Add a question:"),
      ...qs.map((q) => el("button", { type: "button", class: "pd-q", onclick: () => addQ(q) }, q))) : null));
  const tags = el("input", { id: "pdH", type: "text", value: (e.hashtags || []).join(" "), placeholder: "#gta6 #gtavi #rockstar" });
  tags.addEventListener("change", () => save({ hashtags: tags.value }).then((ok) => { if (ok) tags.value = current.posts[platform].hashtags.join(" "); }));
  const defTags = () => ((current.defaults && current.defaults.hashtags) || []).join(" ");
  const defNote = el("span", {});
  const paintDef = () => defNote.replaceChildren(defTags() ? `New posts start with: ${defTags()}` : "Save your niche hashtags once and every new post starts with them.");
  paintDef();
  const saveDef = el("button", { type: "button", class: "btn small ghost", onclick: async () => {
    try {
      current.defaults = { ...(current.defaults || {}), ...(await send("PUT", "/api/saved/post-defaults", { hashtags: tags.value })) };
      paintDef();
      toast(defTags() ? "Saved as your default hashtags" : "Default hashtags cleared");
    } catch (err) { toast(err.message); }
  } }, "★ Use these on every new post");
  fields.append(el("div", { class: "field" }, el("label", { for: "pdH" }, "Hashtags ", el("span", { class: "count" }, `up to ${lim.hashtags}`)), tags,
    el("div", { class: "pd-def" }, defNote, saveDef)));

  const posted = el("input", { type: "checkbox" });
  posted.checked = !!e.posted;
  posted.addEventListener("change", async () => {
    if (await save({ posted: posted.checked })) {
      toast(posted.checked ? `Marked as posted on ${current.labels[platform]}` : "Unmarked");
      const lbl = [...$("pdTabs").querySelectorAll("label")].find((l) => l.querySelector("input").value === platform);
      if (lbl) lbl.lastChild.textContent = current.labels[platform] + (posted.checked ? " ✓" : "");
    } else posted.checked = !posted.checked;
  });
  const now = () => ({ caption: cap.value, hashtags: [...new Set(tags.value.split(/[\s,#]+/).filter(Boolean).map((t) => `#${t}`))] });
  const act = $("pdActions");
  act.innerHTML = "";
  // one click for posting by hand: the text goes to the clipboard and the video starts downloading
  const quick = el("button", { type: "button", class: "btn primary small" },
    platform === "shorts" ? "Copy description + download" : "Copy caption + download");
  quick.addEventListener("click", async () => {
    let copied = true;
    try { await navigator.clipboard.writeText(postText(now())); } catch { copied = false; }
    const a = el("a", { href: `/api/saved/video?path=${enc(current.path)}&download=1`, download: current.name, hidden: "" });
    document.body.append(a);
    a.click();
    a.remove();
    toast((hookPending() ? "Adding the hook — the download starts in a few seconds · " : "")
      + (copied
        ? "Caption copied · video downloading — AirDrop it to your phone, then + in the app and paste"
        : "Video downloading — copy the caption by hand (the clipboard was blocked)"));
  });
  act.append(...[
    tkInbox ? null : quick,                       // with TikTok connected the video goes by Send to TikTok
    el("button", { type: "button", class: "btn small", onclick: () => copy(postText(now()), "Text") },
      platform === "shorts" ? "Copy description + hashtags" : "Copy caption + hashtags"),
    titleIn ? el("button", { type: "button", class: "btn small", onclick: () => copy(titleIn.value, "Title") }, "Copy title") : null,
    tkInbox ? null : el("a", { class: "btn small", href: `/api/saved/video?path=${enc(current.path)}&download=1`, download: current.name,
      onclick: () => { if (hookPending()) toast("Adding the hook — the download starts in a few seconds"); } }, "Download video"),
    tkInbox ? null : el("button", { type: "button", class: "btn small", onclick: () => {
      if (hookPending()) toast("Adding the hook — Finder opens in a few seconds, in the “With hook” folder");
      send("POST", "/api/saved/reveal", { path: current.path }).catch((x) => toast(x.message));
    } }, "Show in Finder"),
    el("label", { class: `use posted${e.posted ? " on" : ""}` }, posted, el("span", {}, "Posted")),
  ].filter(Boolean));
  posted.addEventListener("change", () => posted.parentElement.classList.toggle("on", posted.checked));
  $("pdHow").textContent = tkInbox
    ? "On your phone: open TikTok → Inbox → the notification of the video → paste the text → Post."
    : HOW[platform] || "";
  document.querySelectorAll("#postDlg .tk-send").forEach((n) => n.remove());
  if (platform === "tiktok") paintTikTok(act, now);
}

// typing saves after a short pause; switching network or closing saves right away
let pending = null;
function queue(patch) {
  clearTimeout(saveTimer);
  pending = { p: platform, patch: { ...(pending && pending.p === platform ? pending.patch : {}), ...patch } };
  saveTimer = setTimeout(flush, 600);
}
function flush() {
  clearTimeout(saveTimer);
  if (!pending) return;
  const { p, patch } = pending;
  pending = null;
  save(patch, true, p);
}

// ------------------------------------------------------------------ send to TikTok (inbox draft)
const TK_STATUS = {
  PROCESSING_UPLOAD: "TikTok is receiving the video…",
  PROCESSING_DOWNLOAD: "TikTok is receiving the video…",
  SEND_TO_USER_INBOX: "In your TikTok inbox ✓ — open TikTok on your phone, tap the notification, paste the caption and post.",
  PUBLISH_COMPLETE: "Posted on TikTok ✓",
  FAILED: "TikTok couldn't process the video",
};
const SLOW = "TikTok got the whole file and is still processing it — in Sandbox this can take 10–30 minutes. "
  + "You can close this window; it shows the latest status whenever you open the video again.";
const tkText = (s) => (TK_STATUS[s.status] || s.status) + (s.fail_reason ? ` (${s.fail_reason})` : "");

function paintTikTok(act, now) {
  const box = el("div", { class: "tk-send", id: "pdTk" });
  act.after(box);
  if (!tiktok || !tiktok.connected) {
    box.append(el("span", {}, "Send it straight to your TikTok inbox: "),
      el("a", { href: "/settings#social" }, tiktok && tiktok.configured ? "connect TikTok in Settings" : "set up TikTok in Settings"));
    return;
  }
  const e = current.posts.tiktok;
  const who = (tiktok.account && tiktok.account.display_name) || "your account";
  const line = el("span", { class: "tk-line" }, e.sent_at
    ? `Sent to ${who}'s inbox on ${new Date(e.sent_at * 1000).toLocaleString()}.`
    : `Sends the video to ${who}'s TikTok inbox as a draft. The caption is copied for you to paste.`);
  const btn = el("button", { type: "button", class: "btn small tk-btn" }, e.sent_at ? "Send again" : "Send to TikTok");
  btn.addEventListener("click", async () => {
    const rel = current.path;
    const post = current.posts.tiktok;
    btn.disabled = true;
    line.textContent = hookPending() ? "Adding the hook and uploading to TikTok…" : "Uploading to TikTok…";
    copy(postText(now()), "Caption");
    try {
      const r = await fetch("/api/saved/tiktok", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: rel }) });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
      post.sent_at = Date.now() / 1000;
      post.publish_id = data.publish_id;
      let last = null;
      for (let i = 0; i < 40; i++) {                 // ~2 min
        await new Promise((ok) => setTimeout(ok, 3000));
        let s;
        try { s = await getJSON(`/api/social/tiktok/publish/${enc(data.publish_id)}`); } catch { continue; }
        last = s.status;
        line.textContent = tkText(s);
        if (["SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"].includes(s.status)) break;
      }
      if (!last || last.startsWith("PROCESSING")) line.textContent = SLOW;
    } catch (err) {
      line.textContent = err.message;
      line.classList.add("err");
    } finally { btn.disabled = false; btn.textContent = "Send again"; }
  });
  box.append(btn, line);
  // sent before: ask TikTok where it is now
  if (e.sent_at && e.publish_id) {
    const sentAt = e.sent_at, pid = e.publish_id;
    getJSON(`/api/social/tiktok/publish/${enc(pid)}`).then((s) => {
      if (!line.isConnected || btn.disabled) return;
      const when = new Date(sentAt * 1000).toLocaleString();
      line.textContent = s.status.startsWith("PROCESSING") && Date.now() / 1000 - sentAt > 120
        ? `Sent on ${when}. ${SLOW}` : `Sent on ${when}: ${tkText(s)}`;
      line.classList.toggle("err", s.status === "FAILED");
    }).catch(() => {});
  }
}
