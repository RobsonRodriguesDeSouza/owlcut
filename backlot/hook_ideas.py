"""Hook ideas for a finished clip (Publish screen).

The clip as viewers will see it is listened to — speech with timestamps (faster-whisper) and
loudness per second — and those facts go to a language model, which returns a short analysis and
three on-screen hooks with different angles. Two engines: a local Ollama model (free, the
default when Ollama runs) or Claude (the local Claude Code CLI, no tools, no project settings). Results are cached per file (path + size + mtime), so reopening a post is instant.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from statistics import median
from typing import Any, Optional

from backlot.state import REPO_ROOT

CACHE_FILE = REPO_ROOT / ".backlot" / "hook_ideas.json"
MODEL = "sonnet"
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = f"http://{OLLAMA_URL}"
# the first installed one wins; OWLCUT_HOOK_MODEL picks another
OLLAMA_PREFER = ("gemma4", "qwen3", "gemma3", "llama3.3", "mistral-small", "llama3.1", "qwen2.5:")
_lock = threading.Lock()

SYSTEM = (
    "You are a short-form video editor who writes the on-screen hook (the text shown in the first "
    "2-3 seconds) for TikTok, Reels and Shorts. You are given facts measured from one clip: its "
    "speech with timestamps and its loudness over time. Be concrete and honest: every hook must be "
    "true to what actually happens in the clip — tease it, never invent it."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "What happens in the clip, one sentence."},
        "opening_score": {"type": "integer", "minimum": 1, "maximum": 10,
                          "description": "How well the first 3 seconds stop the scroll."},
        "opening": {"type": "string", "description": "Why that score, one sentence."},
        "best_moment": {"type": "object", "properties": {
            "at": {"type": "number", "description": "Seconds into the clip."},
            "why": {"type": "string"}}, "required": ["at", "why"]},
        "tips": {"type": "array", "maxItems": 3, "items": {"type": "string"},
                 "description": "Short, practical tips for this clip (edit or posting)."},
        "hooks": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "object", "properties": {
            "text": {"type": "string", "description": "The on-screen hook, at most 7 words."},
            "angle": {"type": "string", "description": "One or two words: curiosity, conflict, payoff, relatable, challenge…"},
            "why": {"type": "string", "description": "Why it works for this clip, one sentence."}},
            "required": ["text", "angle", "why"]}},
    },
    "required": ["summary", "opening_score", "opening", "best_moment", "tips", "hooks"],
}


# ---------------------------------------------------------------------------
# Listening to the clip
# ---------------------------------------------------------------------------

def audio_facts(rms: list[float], segments: list[dict[str, Any]], duration: float) -> dict[str, Any]:
    """Numbers an editor would read off the waveform and the transcript (pure, unit tested)."""
    words = sum(len(s["text"].split()) for s in segments)
    speech = sum(max(0.0, s["end"] - s["start"]) for s in segments)
    facts: dict[str, Any] = {
        "duration_s": round(duration, 1),
        "first_speech_at_s": round(segments[0]["start"], 1) if segments else None,
        "speech_share": round(min(1.0, speech / duration), 2) if duration else 0,
        "words_per_minute": round(words * 60 / speech) if speech > 1 else 0,
    }
    if rms:
        mid = median(rms)
        loud = [i for i, v in enumerate(rms) if v > mid + 8]
        peaks: list[int] = []
        for i in sorted(loud, key=lambda i: -rms[i]):            # loudest first, at least 3 s apart
            if all(abs(i - p) >= 3 for p in peaks):
                peaks.append(i)
            if len(peaks) == 3:
                break
        head = rms[:3]
        facts.update({
            "loud_moments_s": sorted(peaks),
            "opening_vs_average_db": round(sum(head) / len(head) - sum(rms) / len(rms), 1),
            "quiet_share": round(sum(v < -45 for v in rms) / len(rms), 2),
        })
    return facts


def listen(video: Path) -> dict[str, Any]:
    """Speech (timed lines) and loudness facts of a finished clip."""
    from backlot import quickclips
    media = quickclips._probe(video)
    if not media["audio"]:
        return {"lines": [], "facts": audio_facts([], [], media["duration"]), "language": None}
    with tempfile.TemporaryDirectory(prefix="owlcut-hook-") as tmp:
        wav = Path(tmp) / "a.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(wav)], check=True, capture_output=True, timeout=300)
        rms = quickclips._rms_per_second(wav)
        seg_iter, info = quickclips._model().transcribe(str(wav), vad_filter=True, beam_size=1)
        segments = [{"start": float(s.start), "end": float(s.end), "text": (s.text or "").strip()}
                    for s in seg_iter if (s.text or "").strip()]
    lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments]
    return {"lines": lines, "facts": audio_facts(rms, segments, media["duration"]), "language": info.language}


# ---------------------------------------------------------------------------
# Asking Claude
# ---------------------------------------------------------------------------

def build_prompt(title: str, heard: dict[str, Any], current_hook: str = "", has_captions: bool = False) -> str:
    lines = "\n".join(heard["lines"]) or "(no speech — gameplay sounds only)"
    return (
        f"Clip: {title}\n"
        f"Speech language: {heard.get('language') or 'unknown'}\n"
        f"Burned-in captions: {'yes' if has_captions else 'no'}\n"
        f"Current on-screen hook: {current_hook or '(none)'}\n\n"
        f"Measured facts (JSON): {json.dumps(heard['facts'])}\n"
        "(loud_moments_s: seconds where the audio jumps well above its usual level — shouting, "
        "gunshots, crashes; opening_vs_average_db < 0 means a quiet start.)\n\n"
        f"Speech with timestamps (seconds):\n{lines}\n\n"
        "Write the analysis and exactly 3 hooks with clearly different angles. Hooks: at most 7 words, "
        "natural and grammatical, readable in 2 seconds, in the clip's speech language (English if unknown), no hashtags, at most "
        "one emoji, no quotation marks. Write for a creator, not an engineer: don't quote the raw "
        "numbers (dB, shares, words per minute) in the text. Tips must be specific to this clip (for example: start at the loud "
        "moment, cut the quiet first seconds, which line to put in the caption)."
    )


def ask_claude(prompt: str) -> dict[str, Any]:
    from backlot.jobs import find_claude
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code wasn't found on this Mac, so the hooks can't be written.")
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
        env.pop(k, None)
    with tempfile.TemporaryDirectory(prefix="owlcut-hook-") as tmp:   # outside the project: no CLAUDE.md
        try:
            out = subprocess.run(
                [claude, "-p", prompt, "--output-format", "json", "--tools", "", "--setting-sources", "",
                 "--model", MODEL, "--system-prompt", SYSTEM, "--json-schema", json.dumps(SCHEMA)],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=180,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Claude took too long to answer. Try again.")
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    result = data.get("structured_output")
    if out.returncode != 0 or data.get("is_error") or not isinstance(result, dict):
        detail = (data.get("result") or out.stderr or "").strip().splitlines()
        raise RuntimeError("Claude couldn't write the hooks" + (f": {detail[-1][:200]}" if detail else "."))
    return result


def local_models() -> list[str]:
    """Installed Ollama chat models that fit this Mac's memory, the best for hooks first
    (preferred family, then the bigger one); [] when Ollama isn't running."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=1.5) as r:
            models = [(m.get("name", ""), int(m.get("size") or 0)) for m in json.load(r).get("models") or []]
    except (OSError, ValueError):
        return []
    try:
        ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        ram = 0
    limit = ram * 0.6 if ram else float("inf")       # leave room for the app, ffmpeg and macOS
    chat = [(m, size) for m, size in models
            if m and size <= limit and not any(x in m for x in ("embed", "coder", "-base", "vision"))]
    rank = lambda ms: (next((i for i, p in enumerate(OLLAMA_PREFER) if ms[0].startswith(p)), len(OLLAMA_PREFER)), -ms[1])
    return [m for m, _ in sorted(chat, key=rank)]


def ollama_model(want: Optional[str] = None) -> Optional[str]:
    """The local model used for hooks: the one asked for when installed, else OWLCUT_HOOK_MODEL, else the best fit."""
    models = local_models()
    from backlot.jobs import _dotenv_value
    for pick in (want, os.environ.get("OWLCUT_HOOK_MODEL", "").strip() or _dotenv_value("OWLCUT_HOOK_MODEL")):
        if pick and pick in models:
            return pick
    return models[0] if models else None


def ask_ollama(prompt: str, model: str) -> dict[str, Any]:
    import urllib.error
    import urllib.request
    body = {"model": model, "stream": False, "format": SCHEMA, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.7},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]}
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.load(r)
        result = json.loads((data.get("message") or {}).get("content") or "")
    except urllib.error.URLError:
        raise RuntimeError("Ollama isn't running. Open the Ollama app, or choose Claude.")
    except (OSError, ValueError):
        raise RuntimeError(f"The local model ({model}) didn't give a usable answer. Try again, or choose Claude.")
    if not isinstance(result, dict):
        raise RuntimeError(f"The local model ({model}) didn't give a usable answer. Try again, or choose Claude.")
    return result


def engines() -> dict[str, Any]:
    """What the Publish screen can offer."""
    from backlot.jobs import find_claude
    return {"ollama": ollama_model(), "models": local_models(), "claude": bool(find_claude())}


def tidy(ideas: dict[str, Any]) -> dict[str, Any]:
    """Local models follow the schema loosely: clamp it into what the screen shows."""
    def txt(v: Any, n: int = 400) -> str:
        return " ".join(str(v or "").split())[:n]
    try:
        score = int(round(float(ideas.get("opening_score") or 5)))
    except (TypeError, ValueError):
        score = 5
    bm = ideas.get("best_moment") if isinstance(ideas.get("best_moment"), dict) else {}
    try:
        at = max(0.0, float(bm.get("at")))
    except (TypeError, ValueError):
        at = None
    hooks = [h for h in ideas.get("hooks") or [] if isinstance(h, dict) and txt(h.get("text"))]
    if not hooks:
        raise RuntimeError("The model didn't write any hooks. Try again.")
    return {
        "summary": txt(ideas.get("summary"), 600),
        "opening_score": min(10, max(1, score)),
        "opening": txt(ideas.get("opening")),
        "best_moment": {"at": at, "why": txt(bm.get("why"))} if at is not None else None,
        "tips": [txt(t) for t in (ideas.get("tips") or []) if txt(t)][:3],
        "hooks": [{"text": txt(h.get("text"), 80).replace('"', "").strip(),
                   "angle": txt(h.get("angle"), 30).strip(" /").lower() or "hook",
                   "why": txt(h.get("why"))} for h in hooks][:3],
    }


# ---------------------------------------------------------------------------
# Cache + entry point
# ---------------------------------------------------------------------------

def _load() -> dict[str, Any]:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _stamp(video: Path) -> str:
    st = video.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def cached(rel: str, video: Path) -> Optional[dict[str, Any]]:
    hit = _load().get(rel)
    return hit["ideas"] if hit and hit.get("stamp") == _stamp(video) else None


def analyze(rel: str, video: Path, title: str, current_hook: str = "", has_captions: bool = False,
            fresh: bool = False, engine: str = "auto", model: Optional[str] = None) -> dict[str, Any]:
    if not fresh:
        hit = cached(rel, video)
        if hit:
            return hit
    model = ollama_model(model) if engine in ("auto", "ollama") else None
    if engine == "ollama" and not model:
        raise RuntimeError("Ollama isn't running (or has no chat model). Open the Ollama app, or choose Claude.")
    heard = listen(video)
    prompt = build_prompt(title, heard, current_hook, has_captions)
    ideas = tidy(ask_ollama(prompt, model) if model else ask_claude(prompt))
    ideas["engine"] = f"Local · {model}" if model else "Claude"
    ideas["facts"] = heard["facts"]
    with _lock:
        data = _load()
        data[rel] = {"stamp": _stamp(video), "ideas": ideas}
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_FILE)
    return ideas


