"""OwlCut quick clips — a long video → vertical captioned clips, fully local.

No Claude involved (zero plan usage). Everything runs on this machine:

1. source: a file uploaded through /api/uploads, or a YouTube link (yt-dlp);
2. transcription: faster-whisper with word timestamps (cached per job);
3. cutting: windows built from whole sentences, either the N "best" by a
   simple heuristic (speech pace, loudness, few pauses, a question/exclamation
   up front, ends on a full stop) or the whole video split into consecutive parts;
4. render: FFmpeg 1080×1920 (fill or blurred-background fit) with word-by-word
   captions burned in through libass.

Jobs live in ``.backlot/quickclips/<id>/quick.json`` (same pattern as rankings).
One job renders at a time; a server restart interrupts a running job.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import threading
import os
import time
import unicodedata
import uuid
import wave
from pathlib import Path
from typing import Any, Callable, Optional

from backlot.state import REPO_ROOT

QUICK_DIR = REPO_ROOT / ".backlot" / "quickclips"

W, H, FPS = 1080, 1920, 30
MAX_CLIPS_ALL = 100
WHISPER_MODEL = "small"

LENGTHS = {
    "short": {"label": "Short · 15–30 s", "min": 15, "max": 30},
    "medium": {"label": "Medium · 30–60 s", "min": 30, "max": 60},
    "long": {"label": "Long · 60–90 s", "min": 60, "max": 90},
}
COUNTS = [3, 5, 8, 10]
FRAMINGS = {
    "auto": "Automatic (fill for vertical videos, zoom for wide ones)",
    "zoom": "Zoom (crops the sides a little — the picture fills most of the screen)",
    "fill": "Fill the screen (crops the sides — best for one person talking)",
    "fit": "Whole frame on a blurred background (nothing is cut off)",
}
# how much of a wide video "zoom" keeps: the picture is cropped to this width/height ratio
ZOOMS = {
    "light": {"label": "Light · 1:1", "aspect": 1.0},
    "medium": {"label": "Medium · 4:5", "aspect": 0.8},
    "strong": {"label": "Strong · 3:4", "aspect": 0.75},
}
DEFAULT_ZOOM = "medium"
CAPTIONS = {
    "highlight": "Word-by-word highlight",
    "clean": "Clean phrases",
    "none": "No captions",
}
ACCENTS = ["#FFD400", "#5BC0DE", "#FF2D55", "#7CFC9A", "#FFFFFF"]
# the scene title written big at the top in the first seconds (the "hook")
HOOKS = {
    "box": "White box",
    "dark": "Dark box",
    "accent": "Colour box",
    "bold": "Bold outline",
    "color": "Colour text",
    "none": "Off",
}
DEFAULT_HOOK = "box"
HOOK_SECONDS = 3.0
# fonts macOS ships, with how wide an average letter is (em, lower case / capitals) for line breaking
HOOK_FONTS = {
    "Arial Black": (0.52, 0.62),
    "Impact": (0.40, 0.46),
    "Avenir Next Heavy": (0.50, 0.60),
    "Futura": (0.48, 0.58),
    "Rockwell": (0.50, 0.60),
    "Marker Felt": (0.44, 0.52),
    "American Typewriter": (0.52, 0.62),
    "Georgia": (0.50, 0.62),
}
HOOK_POSITIONS = {"auto": "Auto", "top": "Top", "middle": "Middle", "bottom": "Bottom"}


def hook_look(raw: Any = None, kind: str = DEFAULT_HOOK, color: str = "") -> dict[str, str]:
    """A valid hook look {kind, font, position, color} from user input (unknown values fall back)."""
    raw = raw if isinstance(raw, dict) else {}
    k = raw.get("kind") if raw.get("kind") in HOOKS and raw.get("kind") != "none" else kind
    if k not in HOOKS or k == "none":
        k = DEFAULT_HOOK
    c = str(raw.get("color") or color or ACCENTS[0])
    return {"kind": k,
            "font": raw.get("font") if raw.get("font") in HOOK_FONTS else "Arial Black",
            "position": raw.get("position") if raw.get("position") in HOOK_POSITIONS else "auto",
            "color": c.upper() if re.fullmatch(r"#[0-9A-Fa-f]{6}", c) else ACCENTS[0]}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_run_lock = threading.Lock()                 # one local job at a time
_cancel: dict[str, threading.Event] = {}
_procs: dict[str, subprocess.Popen] = {}
_FONT = "Arial Black"


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _dir(qid: str) -> Path:
    if not isinstance(qid, str) or not _ID_RE.match(qid):
        raise KeyError(qid)
    d = QUICK_DIR / qid
    if not (d / "quick.json").is_file():
        raise KeyError(qid)
    return d


def _read(qid: str) -> dict[str, Any]:
    return json.loads((_dir(qid) / "quick.json").read_text(encoding="utf-8"))


def _write(qid: str, doc: dict[str, Any]) -> None:
    d = QUICK_DIR / qid
    d.mkdir(parents=True, exist_ok=True)
    doc["updated_at"] = time.time()
    tmp = d / f"quick.json.{uuid.uuid4().hex[:6]}.tmp"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(d / "quick.json")


def _update(qid: str, **fields: Any) -> dict[str, Any]:
    doc = _read(qid)
    doc.update(fields)
    _write(qid, doc)
    return doc


def _slug(text: str) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:40] or "clips"


def hook_options() -> dict[str, Any]:
    return {"kinds": [{"value": k, "label": v} for k, v in HOOKS.items() if k != "none"],
            "fonts": list(HOOK_FONTS), "positions": [{"value": k, "label": v} for k, v in HOOK_POSITIONS.items()],
            "colors": ACCENTS}


def options() -> dict[str, Any]:
    return {
        "lengths": [{"value": k, "label": v["label"]} for k, v in LENGTHS.items()],
        "counts": COUNTS,
        "framings": [{"value": k, "label": v} for k, v in FRAMINGS.items()],
        "zooms": [{"value": k, "label": v["label"]} for k, v in ZOOMS.items()],
        "default_zoom": DEFAULT_ZOOM,
        "captions": [{"value": k, "label": v} for k, v in CAPTIONS.items()],
        "accents": ACCENTS,
        "hooks": [{"value": k, "label": v} for k, v in HOOKS.items()],
        "default_hook": DEFAULT_HOOK, "hook_seconds": HOOK_SECONDS,
        "max_all": MAX_CLIPS_ALL,
        "scene_min": SCENE_MIN, "scene_max": SCENE_MAX, "scenes_max": SCENES_MAX,
    }


def _public(doc: dict[str, Any]) -> dict[str, Any]:
    qid = doc["id"]
    out = dict(doc)
    clips = []
    for c in doc.get("clips") or []:
        c = dict(c)
        c["video_url"] = f"/api/quickclips/{qid}/clip/{c['id']}?v={int(c.get('rendered_at') or 0)}"
        c["download_url"] = f"/api/quickclips/{qid}/clip/{c['id']}?download=1"
        c["thumb_url"] = f"/api/quickclips/{qid}/thumb/{c['id']}?v={int(c.get('rendered_at') or 0)}"
        clips.append(c)
    out["clips"] = clips
    return out


def get(qid: str) -> dict[str, Any]:
    doc = _read(qid)
    # a worker thread does not survive a server restart
    if doc.get("status") == "running" and qid not in _cancel:
        doc["status"] = "error"
        doc["error"] = "The OwlCut server restarted while this was running. Start it again."
        _write(qid, doc)
        discard_source(qid)
        doc = _read(qid)
    return _public(doc)


def export(qid: str):
    """Mirror the rendered clips into ~/Documents/OwlCutVideos/Clips/<title>_<date-time>/."""
    from backlot import exports
    try:
        d = _dir(qid)
        doc = _read(qid)
    except (KeyError, OSError, ValueError):
        return None
    files = []
    for i, c in enumerate(doc.get("clips") or [], 1):
        label = f"{i:02d} - {c.get('title') or c['id']}"
        files.append((d / "clips" / f"{c['id']}.mp4", f"{label}.mp4"))
    return exports.publish("clips", f"quick:{qid}", doc.get("title") or qid, doc.get("created_at"), files)


def list_all() -> list[dict[str, Any]]:
    out = []
    if not QUICK_DIR.is_dir():
        return out
    for p in QUICK_DIR.glob("*/quick.json"):
        try:
            doc = get(p.parent.name)
        except (KeyError, OSError, json.JSONDecodeError):
            continue
        out.append({k: doc.get(k) for k in ("id", "title", "status", "progress", "error", "created_at", "updated_at")}
                   | {"clip_count": len(doc.get("clips") or [])})
    out.sort(key=lambda d: d.get("updated_at") or 0, reverse=True)
    return out


def delete(qid: str, include_exports: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Delete a quick clips job (clips, the copy of the video, transcript). ``dry_run`` only reports."""
    from backlot import exports
    from backlot.jobs import _du
    d = _dir(qid)
    if qid in _cancel:
        raise RuntimeError("Cancel it first — it's still running.")
    export = exports.existing_folder("clips", f"quick:{qid}")
    report = {"id": qid, "bytes": _du(d, export) if include_exports else exports.dir_size(d),
              "export": str(export) if export else None, "with_exports_bytes": _du(d, export)}
    if dry_run:
        return report
    shutil.rmtree(d, ignore_errors=True)
    exports.forget("clips", f"quick:{qid}", delete_files=include_exports)
    return report


def clip_path(qid: str, cid: str, kind: str = "video") -> Path:
    d = _dir(qid)
    if not re.fullmatch(r"q\d{2,3}", cid or ""):
        raise KeyError(cid)
    p = d / "clips" / (f"{cid}.mp4" if kind == "video" else f"{cid}.jpg")
    if not p.is_file():
        raise KeyError(cid)
    return p


# ---------------------------------------------------------------------------
# Create / cancel
# ---------------------------------------------------------------------------

def _clean_form(form: dict[str, Any]) -> dict[str, Any]:
    length = form.get("length") if form.get("length") in LENGTHS else "medium"
    mode = form.get("mode") if form.get("mode") in ("all", "manual") else "best"
    try:
        count = int(form.get("count") or 5)
    except (TypeError, ValueError):
        count = 5
    count = max(1, min(20, count))
    framing = form.get("framing") if form.get("framing") in FRAMINGS else "auto"
    zoom = form.get("zoom") if form.get("zoom") in ZOOMS else DEFAULT_ZOOM
    captions = form.get("captions") if form.get("captions") in CAPTIONS else "highlight"
    accent = str(form.get("accent") or ACCENTS[0])
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = ACCENTS[0]
    from backlot.clipper import parse_ts
    f_start = parse_ts(str(form.get("focus_start") or "")) if form.get("focus_start") else None
    f_end = parse_ts(str(form.get("focus_end") or "")) if form.get("focus_end") else None
    if f_start is not None and f_end is not None and f_end <= f_start:
        f_end = None
    hook = form.get("hook") if form.get("hook") in HOOKS else DEFAULT_HOOK
    tighten = form.get("tighten")
    tighten = True if tighten is None else tighten not in (False, 0, "0", "false", "off", "")
    out = {"length": length, "mode": mode, "count": count, "framing": framing, "zoom": zoom,
           "captions": captions, "accent": accent.upper(), "focus_start": f_start, "focus_end": f_end,
           "hook": hook, "tighten": tighten}
    if mode == "manual":
        out["scenes"] = _clean_scenes(form.get("scenes"))
    return out


SCENE_MIN, SCENE_MAX, SCENES_MAX = 1.0, 90.0, 20


def _clean_scenes(raw: Any) -> list[dict[str, Any]]:
    """The scenes the user marked: [{start, end, title}], in their order. ValueError with a readable message."""
    from backlot.clipper import parse_ts
    if not isinstance(raw, list) or not raw:
        raise ValueError("Mark at least one scene.")
    if len(raw) > SCENES_MAX:
        raise ValueError(f"Use at most {SCENES_MAX} scenes.")
    out = []
    for i, sc in enumerate(raw, 1):
        if not isinstance(sc, dict):
            raise ValueError(f"Scene {i} is not valid.")
        try:
            a = sc["start"] if isinstance(sc.get("start"), (int, float)) else parse_ts(str(sc.get("start") or ""))
            b = sc["end"] if isinstance(sc.get("end"), (int, float)) else parse_ts(str(sc.get("end") or ""))
        except (ValueError, TypeError, KeyError):
            a = b = None
        if a is None or b is None or a < 0:
            raise ValueError(f"Scene {i}: set a start and an end.")
        if b - a < SCENE_MIN:
            raise ValueError(f"Scene {i}: the end must be at least {SCENE_MIN:g} s after the start.")
        if b - a > SCENE_MAX:
            raise ValueError(f"Scene {i} is longer than {SCENE_MAX:g} s.")
        title = re.sub(r"\s+", " ", str(sc.get("title") or "")).strip()[:80]
        out.append({"start": round(float(a), 2), "end": round(float(b), 2), "title": title})
    return out


def create(form: dict[str, Any]) -> dict[str, Any]:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("FFmpeg was not found on this machine.")
    if _run_lock.locked():
        raise RuntimeError("Another local clips job is running. Wait for it to finish or cancel it.")
    opts = _clean_form(form)
    source: dict[str, Any]
    if form.get("upload_id"):
        from backlot import uploads
        try:
            info = uploads.ready_info(str(form["upload_id"]))
        except KeyError:
            raise ValueError("The uploaded video was not found; upload it again.")
        source = {"type": "upload", "upload_id": info["upload_id"], "name": info["name"],
                  "title": info.get("title") or Path(info["name"]).stem, "duration": info.get("duration")}
    else:
        from backlot.clipper import parse_link
        link = parse_link(str(form.get("url") or ""))   # ValueError with a user-facing message
        source = {"type": "youtube", "url": link["url"], "video_id": link["video_id"],
                  "title": str(form.get("source_title") or "").strip()[:120] or link["video_id"]}

    title = (str(form.get("title") or "").strip() or f"Quick clips — {source['title']}")[:120]
    qid = f"{_slug(source['title'])}-{uuid.uuid4().hex[:6]}"
    d = QUICK_DIR / qid
    d.mkdir(parents=True)
    if source["type"] == "upload":
        from backlot import uploads
        rel = uploads.claim_to(source["upload_id"], d, "source")
        source["path"] = rel
    doc = {
        "id": qid, "title": title, "source": source, "options": opts,
        "status": "running", "error": "", "clips": [],
        "progress": {"step": "source", "done": 0, "total": 0, "message": "Starting…"},
        "created_at": time.time(),
    }
    _write(qid, doc)
    _cancel[qid] = threading.Event()
    threading.Thread(target=_run, args=(qid,), daemon=True, name=f"quickclips-{qid}").start()
    return _public(doc)


def cancel(qid: str) -> dict[str, Any]:
    _dir(qid)
    ev = _cancel.get(qid)
    if ev:
        ev.set()
        proc = _procs.get(qid)
        if proc and proc.poll() is None:
            proc.terminate()
    else:
        doc = _read(qid)
        if doc.get("status") == "running":
            _update(qid, status="cancelled", error="")
    return get(qid)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def _progress(qid: str, step: str, done: int, total: int, message: str) -> None:
    _update(qid, progress={"step": step, "done": done, "total": total, "message": message})


def _check(qid: str) -> None:
    ev = _cancel.get(qid)
    if ev and ev.is_set():
        raise Cancelled()


def _sh(qid: str, cmd: list[str], *, cwd: Optional[Path] = None, timeout: int = 3600) -> subprocess.CompletedProcess:
    _check(qid)
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _procs[qid] = proc
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError(f"{Path(cmd[0]).name} took too long.")
    finally:
        _procs.pop(qid, None)
    _check(qid)
    if proc.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} failed: {err.strip()[-400:]}")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def discard_source(qid: str) -> int:
    """Delete the downloaded/uploaded original and the extracted audio of a job (the clips stay).
    OwlCut keeps nothing it no longer needs; cutting the same video again downloads it again."""
    d = _dir(qid)
    freed = 0
    for f in (list(d.glob("source.*")) + list(d.glob("source*.part")) + list(d.glob("*.ytdl")) + [d / "audio.wav"]
              + list(d.glob("scene*.*"))):
        try:
            if f.is_file():
                freed += f.stat().st_size
                f.unlink()
        except OSError:
            pass
    if freed:
        try:
            doc = _read(qid)
            doc.setdefault("source", {})["discarded_at"] = time.time()
            _write(qid, doc)
        except (KeyError, OSError, ValueError):
            pass
    return freed


def _run(qid: str) -> None:
    with _run_lock:
        try:
            _pipeline(qid)
        except Cancelled:
            _update(qid, status="cancelled", error="",
                    progress={"step": "cancelled", "done": 0, "total": 0, "message": "Cancelled."})
        except Exception as exc:  # surface any failure on the page
            _update(qid, status="error", error=str(exc)[:600])
        finally:
            _cancel.pop(qid, None)
            _procs.pop(qid, None)
            discard_source(qid)


def _pipeline(qid: str) -> None:
    d = _dir(qid)
    doc = _read(qid)
    opts = doc["options"]
    src_info = doc["source"]
    if opts.get("mode") == "manual":
        return _pipeline_scenes(qid, d, doc)

    # 1 — source
    if src_info["type"] == "youtube":
        _progress(qid, "source", 0, 0, "Downloading the video from YouTube…")
        src = _download(qid, src_info["url"], d)
        src_info["path"] = src.name
        _update(qid, source=src_info)
    src = d / src_info["path"]
    media = _probe(src)
    src_info.update({"duration": media["duration"], "width": media["w"], "height": media["h"], "has_audio": media["audio"]})
    _update(qid, source=src_info)

    # 2 — transcript
    words: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    rms: list[float] = []
    if media["audio"]:
        wav = d / "audio.wav"
        if not wav.is_file():
            _progress(qid, "audio", 0, 0, "Extracting the audio…")
            _sh(qid, ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                      "-c:a", "pcm_s16le", str(wav)])
        rms = _rms_per_second(wav)
        segments, words = _transcribe(qid, wav, media["duration"], d / "transcript.json")

    # 3 — windows
    _progress(qid, "pick", 0, 0, "Picking the clips…")
    windows = plan_clips(segments, words, rms, media["duration"], opts)
    if not windows:
        raise RuntimeError("Couldn't find any clip in this video (no speech and too short?).")

    # 4 — render
    out_dir = d / "clips"
    out_dir.mkdir(exist_ok=True)
    clips = []
    for i, w in enumerate(windows, 1):
        cid = f"q{i:02d}"
        _progress(qid, "render", i - 1, len(windows), f"Rendering clip {i} of {len(windows)}…")
        info: dict[str, Any] = {}
        out_dur = _render_clip(qid, src, media, dict(w, hook=""), words, opts, out_dir, cid, info)
        clip = {"id": cid, "start": round(w["start"], 2), "end": round(w["end"], 2),
                "duration": round(out_dur, 2), "title": w["title"], "transcript": w["text"],
                "score": w.get("score"), "rendered_at": time.time(),
                "hook": "", "hook_burned": False, "spoken": info.get("spoken", False),
                "size": (out_dir / f"{cid}.mp4").stat().st_size}
        clips.append(clip)
        _update(qid, clips=clips)
        export(qid)
    _update(qid, status="done", error="",
            progress={"step": "done", "done": len(clips), "total": len(clips), "message": "All clips are ready."})


def _pipeline_scenes(qid: str, d: Path, doc: dict[str, Any]) -> None:
    """The user chose the scenes: get only those stretches, transcribe each one, render one clip per scene."""
    opts, src_info = doc["options"], doc["source"]
    scenes = opts.get("scenes") or []
    n = len(scenes)
    full = None                                          # an uploaded file: cut the scenes straight from it
    if src_info["type"] != "youtube":
        full = d / src_info["path"]
        fm = _probe(full)
        src_info.update({"duration": fm["duration"], "width": fm["w"], "height": fm["h"], "has_audio": fm["audio"]})
        _update(qid, source=src_info)
    out_dir = d / "clips"
    out_dir.mkdir(exist_ok=True)
    clips = []
    for i, sc in enumerate(scenes, 1):
        cid = f"q{i:02d}"
        if full is not None:
            if fm["duration"] and sc["start"] >= fm["duration"]:
                raise RuntimeError(f"Scene {i} starts after the end of the video.")
            src, media = full, fm
            win_start, win_end = sc["start"], min(sc["end"], fm["duration"] or sc["end"])
        else:
            _progress(qid, "source", i - 1, n, f"Downloading scene {i} of {n} from YouTube…")
            src = _download_section(qid, src_info["url"], d, f"scene{i:02d}", sc["start"], sc["end"])
            media = _probe(src)
            if not src_info.get("width"):
                src_info.update({"width": media["w"], "height": media["h"], "has_audio": media["audio"]})
                _update(qid, source=src_info)
            win_start, win_end = 0.0, min(sc["end"] - sc["start"], media["duration"] or (sc["end"] - sc["start"]))
        dur = max(0.5, win_end - win_start)
        words: list[dict[str, Any]] = []
        if media["audio"] and opts["captions"] != "none":
            wav = d / f"scene{i:02d}_audio.wav"
            _progress(qid, "transcribe", i - 1, n, f"Transcribing scene {i} of {n}…")
            _sh(qid, ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{win_start:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
                      "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
            _, rel = _transcribe(qid, wav, dur, d / f"scene{i:02d}_transcript.json", report=False)
            words = [{"start": w["start"] + win_start, "end": w["end"] + win_start, "w": w["w"]} for w in rel]
        text = " ".join(w["w"] for w in words).strip()
        title = sc.get("title") or (_title_from(text) if text else f"Scene {i}")
        _progress(qid, "render", i - 1, n, f"Rendering clip {i} of {n}…")
        # the clip is rendered clean: the scene title is kept as its hook and drawn on when publishing
        info: dict[str, Any] = {}
        out_dur = _render_clip(qid, src, media, {"start": win_start, "end": win_end, "hook": ""},
                               words, opts, out_dir, cid, info)
        clips.append({"id": cid, "start": sc["start"],
                      "end": round(sc["start"] + dur, 2), "duration": round(out_dur, 2), "title": title,
                      "transcript": text, "score": None, "rendered_at": time.time(),
                      "hook": (sc.get("title") or "") if opts.get("hook", DEFAULT_HOOK) != "none" else "",
                      "hook_burned": False, "spoken": info.get("spoken", False),
                      "size": (out_dir / f"{cid}.mp4").stat().st_size})
        _update(qid, clips=clips)
        export(qid)
    _update(qid, status="done", error="",
            progress={"step": "done", "done": len(clips), "total": len(clips), "message": "All clips are ready."})


def _download_section(qid: str, url: str, dest: Path, name: str, start: float, end: float) -> Path:
    """Only [start, end] of a YouTube video (cut on exact frames), not the whole file."""
    import yt_dlp
    from yt_dlp.utils import download_range_func

    def hook(st: dict[str, Any]) -> None:
        _check(qid)

    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(dest / f"{name}.%(ext)s"),
        "download_ranges": download_range_func(None, [(float(start), float(end))]),
        "force_keyframes_at_cuts": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "overwrites": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Cancelled:
        raise
    except Exception as exc:
        raise RuntimeError(f"Download failed: {str(exc)[:300]}") from exc
    for f in dest.glob(f"{name}.*"):
        if f.suffix in (".mp4", ".mkv", ".webm") and f.stat().st_size > 0:
            return f
    raise RuntimeError("The download produced no video file.")


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------

def _download(qid: str, url: str, dest: Path) -> Path:
    import yt_dlp

    def hook(st: dict[str, Any]) -> None:
        _check(qid)
        if st.get("status") == "downloading":
            done, total = st.get("downloaded_bytes") or 0, st.get("total_bytes") or st.get("total_bytes_estimate") or 0
            if total:
                pct = int(done * 100 / total)
                _progress(qid, "source", pct, 100, f"Downloading the video from YouTube… {pct}%")

    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(dest / "source.%(ext)s"),
        "progress_hooks": [hook],
        "overwrites": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Cancelled:
        raise
    except Exception as exc:
        raise RuntimeError(f"Download failed: {str(exc)[:300]}") from exc
    for f in dest.glob("source.*"):
        if f.suffix in (".mp4", ".mkv", ".webm") and f.stat().st_size > 0:
            return f
    raise RuntimeError("The download produced no video file.")


def _probe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,width,height:stream_side_data=rotation:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    info = json.loads(out.stdout or "{}")
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("This file has no video track.")
    w, h = int(v.get("width") or 1920), int(v.get("height") or 1080)
    for sd in v.get("side_data_list", []) or []:
        if abs(int(sd.get("rotation", 0) or 0)) in (90, 270):
            w, h = h, w
    return {"w": w, "h": h, "audio": any(s.get("codec_type") == "audio" for s in streams),
            "duration": float((info.get("format") or {}).get("duration") or 0)}


def _rms_per_second(wav: Path) -> list[float]:
    """Loudness (dBFS) of each second of a 16 kHz mono PCM file."""
    import numpy as np
    with wave.open(str(wav), "rb") as f:
        rate = f.getframerate()
        data = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    n = len(data) // rate
    if n == 0:
        return []
    blocks = data[: n * rate].reshape(n, rate)
    rms = np.sqrt(np.mean(blocks ** 2, axis=1)) + 1e-9
    return [float(x) for x in 20 * np.log10(rms)]


_whisper = None


def _model():
    """The speech model, loaded once and reused (loading takes several seconds)."""
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _whisper


def _transcribe(qid: str, wav: Path, duration: float, cache: Path, report: bool = True) -> tuple[list, list]:
    if cache.is_file():
        data = json.loads(cache.read_text(encoding="utf-8"))
        return data["segments"], data["words"]
    if report:
        _progress(qid, "transcribe", 0, 100, "Loading the speech model…")
    model = _model()
    seg_iter, info = model.transcribe(str(wav), word_timestamps=True, vad_filter=True, beam_size=1)
    segments, words = [], []
    for seg in seg_iter:
        _check(qid)
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append({"start": float(seg.start), "end": float(seg.end), "text": text})
        for wd in seg.words or []:
            t = (wd.word or "").strip()
            if t:
                words.append({"start": float(wd.start), "end": float(wd.end), "w": t})
        if report:
            pct = min(99, int(seg.end * 100 / duration)) if duration else 0
            _progress(qid, "transcribe", pct, 100, f"Transcribing the speech… {pct}%")
    cache.write_text(json.dumps({"language": info.language, "segments": segments, "words": words},
                                ensure_ascii=False), encoding="utf-8")
    return segments, words


# ---------------------------------------------------------------------------
# Picking the clips (pure functions — unit tested)
# ---------------------------------------------------------------------------

_TERMINAL = re.compile(r"[.!?…]['\")\]]*$")


def _window_text(segments: list[dict[str, Any]], a: int, b: int) -> str:
    return " ".join(s["text"] for s in segments[a:b + 1]).strip()


def _title_from(text: str) -> str:
    first = re.split(r"(?<=[.!?…])\s+", text.strip(), maxsplit=1)[0]
    first = first.strip(" .,…")
    return (first[:57].rsplit(" ", 1)[0] + "…") if len(first) > 60 else (first or "Clip")


def _windows_from(segments: list[dict[str, Any]], i: int, lo: float, hi: float, gap_break: float = 3.0) -> Optional[tuple[int, int]]:
    """Longest-sensible window starting at segment i: at least `lo` seconds,
    at most `hi`, preferring to end on a full sentence. None if impossible."""
    start = segments[i]["start"]
    best_end, best_any = None, None
    for j in range(i, len(segments)):
        if j > i and segments[j]["start"] - segments[j - 1]["end"] > gap_break:
            break
        dur = segments[j]["end"] - start
        if dur > hi:
            break
        if dur >= lo:
            best_any = j
            if _TERMINAL.search(segments[j]["text"]):
                best_end = j
                # stop at the first clean ending after ~70% of the range
                if dur >= lo + 0.7 * (hi - lo):
                    break
    if best_end is not None:
        return i, best_end
    if best_any is not None:
        return i, best_any
    return None


def _score(segments: list[dict[str, Any]], words: list[dict[str, Any]], rms: list[float],
           a: int, b: int, lo_db: float, hi_db: float) -> int:
    s, e = segments[a]["start"], segments[b]["end"]
    dur = max(0.1, e - s)
    ws = [w for w in words if w["start"] >= s - 0.05 and w["end"] <= e + 0.05]
    wps = len(ws) / dur
    pace = min(1.0, max(0.0, (wps - 1.2) / (3.4 - 1.2)))
    secs = rms[int(s): max(int(s) + 1, int(math.ceil(e)))] if rms else []
    if secs and hi_db > lo_db:
        energy = min(1.0, max(0.0, (sum(secs) / len(secs) - lo_db) / (hi_db - lo_db)))
    else:
        energy = 0.5
    gaps = sum(max(0.0, ws[k + 1]["start"] - ws[k]["end"] - 0.35) for k in range(len(ws) - 1)) if ws else dur
    fluency = 1.0 - min(1.0, gaps / dur * 2.5)
    head = segments[a]["text"]
    hook = 1.0 if re.search(r"[?!]", head) else 0.0
    clean_end = 1.0 if _TERMINAL.search(segments[b]["text"]) else 0.0
    score = 34 * pace + 28 * energy + 18 * fluency + 10 * hook + 10 * clean_end
    return int(round(min(100.0, max(0.0, score))))


def plan_clips(segments: list[dict[str, Any]], words: list[dict[str, Any]], rms: list[float],
               duration: float, opts: dict[str, Any]) -> list[dict[str, Any]]:
    lo, hi = LENGTHS[opts["length"]]["min"], LENGTHS[opts["length"]]["max"]
    f_start, f_end = opts.get("focus_start"), opts.get("focus_end")
    if f_start is not None or f_end is not None:   # only the range the user marked
        a = f_start or 0.0
        b = f_end if f_end is not None else float("inf")
        segments = [s for s in segments if s["start"] >= a - 0.5 and s["end"] <= b + 0.5]
    if not segments:
        return _plan_without_speech(duration, lo, hi, opts)
    sorted_db = sorted(rms) if rms else []
    lo_db = sorted_db[int(len(sorted_db) * 0.15)] if sorted_db else 0.0
    hi_db = sorted_db[int(len(sorted_db) * 0.95) - 1] if sorted_db else 0.0

    def make(a: int, b: int, score: Optional[int] = None) -> dict[str, Any]:
        s = max(0.0, segments[a]["start"] - 0.15)
        e = min(duration or segments[b]["end"] + 0.3, segments[b]["end"] + 0.35)
        text = _window_text(segments, a, b)
        return {"start": s, "end": e, "text": text, "title": _title_from(text),
                "score": score if score is not None else _score(segments, words, rms, a, b, lo_db, hi_db)}

    if opts["mode"] == "all":
        out, i = [], 0
        while i < len(segments) and len(out) < MAX_CLIPS_ALL:
            win = _windows_from(segments, i, lo, hi)
            if win is None:
                # too little speech before a long pause: glue it onto the next block if possible
                j = i
                while j + 1 < len(segments) and segments[j + 1]["end"] - segments[i]["start"] <= hi \
                        and segments[j + 1]["start"] - segments[j]["end"] <= 3.0:
                    j += 1
                if segments[j]["end"] - segments[i]["start"] >= lo * 0.5:
                    out.append(make(i, j))
                i = j + 1
                continue
            out.append(make(*win))
            i = win[1] + 1
        return out

    # best N: score every start, keep the top non-overlapping windows
    cands = []
    for i in range(len(segments)):
        win = _windows_from(segments, i, lo, hi)
        if win:
            a, b = win
            cands.append((_score(segments, words, rms, a, b, lo_db, hi_db), a, b))
    cands.sort(key=lambda t: (-t[0], segments[t[1]]["start"]))
    chosen: list[tuple[int, int, int]] = []
    for sc, a, b in cands:
        s, e = segments[a]["start"], segments[b]["end"]
        if all(e <= segments[ca]["start"] or s >= segments[cb]["end"] for _, ca, cb in chosen):
            chosen.append((sc, a, b))
        if len(chosen) >= opts["count"]:
            break
    return [make(a, b, sc) for sc, a, b in chosen]


def _plan_without_speech(duration: float, lo: float, hi: float, opts: dict[str, Any]) -> list[dict[str, Any]]:
    if duration <= 0:
        return []
    size = min(hi, max(lo, (lo + hi) / 2))
    if duration < lo:
        size = duration
    n_all = max(1, int(duration // size))
    starts = [k * size for k in range(min(n_all, MAX_CLIPS_ALL))]
    if opts["mode"] != "all" and len(starts) > opts["count"]:
        step = len(starts) / opts["count"]
        starts = [starts[int(k * step)] for k in range(opts["count"])]
    return [{"start": s, "end": min(duration, s + size), "text": "", "title": f"Part {k + 1}", "score": None}
            for k, s in enumerate(starts)]


# ---------------------------------------------------------------------------
# Captions (ASS) + render
# ---------------------------------------------------------------------------

def _ass_color(hex_color: str, alpha: str = "00") -> str:
    h = hex_color.lstrip("#")
    return f"&H{alpha}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def caption_chunks(words: list[dict[str, Any]], max_words: int = 3, max_chars: int = 18) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for w in words:
        if cur:
            text_len = sum(len(x["w"]) + 1 for x in cur) + len(w["w"])
            gap = w["start"] - cur[-1]["end"]
            if len(cur) >= max_words or text_len > max_chars or gap > 0.6 or re.search(r"[.!?,;:…]$", cur[-1]["w"]):
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def wrap_hook(text: str, size: int, upper: bool, width: int = W - 2 * 110, max_lines: int = 3,
              font: str = "Arial Black") -> list[str]:
    """Break the hook into balanced lines that fit ``width`` (per-font average letter widths in
    HOOK_FONTS, with a margin kept for wide letters)."""
    em = HOOK_FONTS.get(font, HOOK_FONTS["Arial Black"])
    per_line = max(8, int(width / (size * (em[1] if upper else em[0]))))
    words = text.split()
    lines: list[str] = []
    for w in words:
        if lines and len(lines[-1]) + 1 + len(w) <= per_line:
            lines[-1] += " " + w
        else:
            lines.append(w)
    if len(lines) == 2 and len(lines[0]) > len(lines[1]) + 6:      # rebalance "long line / one word"
        all_w = text.split()
        best = None
        for k in range(1, len(all_w)):
            a, b = " ".join(all_w[:k]), " ".join(all_w[k:])
            if len(a) <= per_line and len(b) <= per_line:
                diff = abs(len(a) - len(b))
                if best is None or diff < best[0]:
                    best = (diff, [a, b])
        if best:
            lines = best[1]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,;:") + "…"
    return lines


def hook_style(kind: str, accent: str, font: str = "Arial Black") -> tuple[str, int, bool]:
    """(ASS style line, font size, uppercase) for the hook."""
    font = font if font in HOOK_FONTS else "Arial Black"
    if kind in ("bold", "color"):                     # big letters with a black outline, no box
        fill = _ass_color(accent) if kind == "color" else "&H00FFFFFF"
        return (f"Style: Hook,{font},78,{fill},{fill},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,8,3,8,90,90,300,1",
                78, True)
    if kind == "dark":                                # white letters on a see-through black box
        return (f"Style: Hook,{font},66,&H00FFFFFF,&H00FFFFFF,&H40000000,&H00000000,-1,0,0,0,100,100,0,0,3,20,0,8,110,110,300,1",
                66, False)
    box = _ass_color(accent) if kind == "accent" else "&H00FFFFFF"
    # BorderStyle 3: an opaque box in the outline colour behind dark text
    return (f"Style: Hook,{font},66,&H00141414,&H00141414,{box},&H00000000,-1,0,0,0,100,100,0,0,3,20,0,8,110,110,300,1",
            66, False)


def hook_event(text: str, kind: str, until: float, align: int, margin_v: int, fade: bool = True,
               font: str = "Arial Black", start: float = 0.0) -> str:
    _, size, upper = hook_style(kind, ACCENTS[0], font)
    lines = wrap_hook(_ass_escape(text.upper() if upper else text), size, upper, font=font)
    fx = "\\fad(150,250)" if fade else ""
    return (f"Dialogue: 1,{_ass_time(start)},{_ass_time(until)},Hook,,0,0,{margin_v},,"
            f"{{\\an{align}{fx}}}" + "\\N".join(lines))


def build_ass(words: list[dict[str, Any]], style: str, accent: str, clip_dur: float,
              hook: Optional[dict[str, Any]] = None) -> str:
    """ASS subtitle file for one clip; `words` times are relative to the clip start.
    ``hook`` = {text, kind, until, align, margin_v} adds the title at the top."""
    upper = style == "highlight"
    size = 88 if style == "highlight" else 70
    hook_line = hook_style(hook["kind"], hook.get("color") or accent, hook.get("font") or "Arial Black")[0] if hook else ""
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{_FONT},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,{7 if upper else 5},{2 if upper else 3},2,70,70,620,1
{hook_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    if hook:
        lines.append(hook_event(hook["text"], hook["kind"], hook["until"], hook["align"], hook["margin_v"],
                                hook.get("fade", True), hook.get("font") or "Arial Black", hook.get("start", 0.0)))
    accent_c = _ass_color(accent)
    chunks = caption_chunks(words)
    for ci, ch in enumerate(chunks):
        c_start = ch[0]["start"]
        nxt = chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else clip_dur
        c_end = min(nxt, ch[-1]["end"] + 0.35)
        if c_end <= c_start:
            continue
        toks = [_ass_escape(w["w"].upper() if upper else w["w"]) for w in ch]
        if style == "highlight":
            for wi, w in enumerate(ch):
                s = c_start if wi == 0 else w["start"]
                e = ch[wi + 1]["start"] if wi + 1 < len(ch) else c_end
                if e <= s:
                    continue
                parts = [f"{{\\c{accent_c}}}{t}{{\\c&H00FFFFFF&}}" if k == wi else t for k, t in enumerate(toks)]
                lines.append(f"Dialogue: 0,{_ass_time(s)},{_ass_time(e)},Cap,,0,0,0,,{' '.join(parts)}")
        else:
            lines.append(f"Dialogue: 0,{_ass_time(c_start)},{_ass_time(c_end)},Cap,,0,0,0,,{' '.join(toks)}")
    return header + "\n".join(lines) + "\n"


def zoom_crop(src_w: int, src_h: int, zoom: Optional[str]) -> tuple[int, int]:
    """(w, h) of the centre part of the source that "zoom" keeps (the whole frame when it's already narrow)."""
    if not zoom or zoom not in ZOOMS:
        return src_w, src_h
    cw = min(src_w, int(round(src_h * ZOOMS[zoom]["aspect"] / 2)) * 2)
    return max(2, cw), src_h


def fit_box(src_w: int, src_h: int, zoom: Optional[str] = None) -> tuple[int, int, int, int]:
    """(x, y, w, h) of the footage in the 'blurred background' layout (picture centred on the screen).
    With ``zoom`` the sides are cropped first, so the picture is taller."""
    src_w, src_h = zoom_crop(src_w, src_h, zoom)
    fh = min(H, int(round(W * src_h / max(1, src_w) / 2)) * 2)
    fw = min(W, int(round(fh * src_w / max(1, src_h) / 2)) * 2)
    return (W - fw) // 2, (H - fh) // 2, fw, fh


def resolve_framing(framing: str, src_w: int, src_h: int) -> str:
    return ("fill" if src_w / max(1, src_h) < 0.9 else "zoom") if framing == "auto" else framing


SILENCE_DB, SILENCE_MIN, SILENCE_PAD = -35, 0.8, 0.2


def parse_silences(stderr: str, dur: float) -> list[tuple[float, float]]:
    """(start, end) pairs from ffmpeg silencedetect output; an open silence runs to ``dur``."""
    out: list[tuple[float, float]] = []
    start = None
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", stderr):
        t = max(0.0, min(dur, float(m.group(2))))
        if m.group(1) == "start":
            start = t
        elif start is not None:
            out.append((start, t))
            start = None
    if start is not None:
        out.append((start, dur))
    return out


def keep_ranges(dur: float, silences: list[tuple[float, float]], pad: float = SILENCE_PAD,
                min_gap: float = SILENCE_MIN) -> list[tuple[float, float]]:
    """The parts of a ``dur``-long clip left after cutting each long silence down to ``pad`` on
    either side (none at the very start, so the clip opens straight on the action)."""
    cuts = []
    for a, b in sorted(silences):
        if b - a < min_gap:
            continue
        ca = 0.0 if a <= 0.05 else a + pad
        cb = dur if b >= dur - 0.05 else b - pad
        if cb - ca >= 0.3:
            cuts.append((ca, cb))
    keep, t = [], 0.0
    for ca, cb in cuts:
        if ca > t:
            keep.append((t, ca))
        t = max(t, cb)
    if t < dur:
        keep.append((t, dur))
    keep = [(round(a, 3), round(b, 3)) for a, b in keep if b - a > 0.05]
    if sum(b - a for a, b in keep) < 1.0:               # nearly all silent: leave it alone
        return [(0.0, dur)]
    return keep


def remap_time(t: float, keep: list[tuple[float, float]]) -> Optional[float]:
    """Where moment ``t`` of the original clip lands after the cuts (None if it was cut out)."""
    acc = 0.0
    for a, b in keep:
        if t < a - 0.05:
            return None
        if t <= b + 0.05:
            return acc + max(0.0, min(t, b) - a)
        acc += b - a
    return None


def _silences(qid: str, src: Path, s: float, dur: float) -> list[tuple[float, float]]:
    r = _sh(qid, ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{s:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
                  "-vn", "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN}", "-f", "null", "-"], timeout=600)
    return parse_silences(r.stderr or "", dur)


def mark_rects(png: Path, ox: int = 0, oy: int = 0) -> list[tuple[int, int, int, int]]:
    """(x, y, w, h) of each separate band of visible pixels in a watermark overlay (logo + handle,
    side logo…), so the hook can avoid them."""
    from PIL import Image
    with Image.open(png) as im:
        alpha = im.convert("RGBA").getchannel("A")
        w, h = alpha.size
        rows = [alpha.crop((0, y, w, y + 1)).getbbox() for y in range(h)]
    rects, run = [], None
    for y, bb in enumerate(rows + [None]):
        if bb and run is None:
            run = [y, bb[0], bb[2]]
        elif bb:
            run[1], run[2] = min(run[1], bb[0]), max(run[2], bb[2])
        elif run is not None:
            rects.append((ox + run[1], oy + run[0], run[2] - run[1], y - run[0]))
            run = None
    return rects


def hook_place(box: Optional[tuple[int, int, int, int]], text: str, kind: str,
               marks: Optional[list[tuple[int, int, int, int]]] = None, position: str = "auto",
               font: str = "Arial Black") -> tuple[int, int]:
    """(ASS alignment, MarginV) for the hook, clear of TikTok's top bar, of the captions and of the
    watermark. Auto: in the band above the picture when it's tall enough, else just inside its top."""
    _, size, upper = hook_style(kind, ACCENTS[0], font)
    height = len(wrap_hook(text, size, upper, font=font)) * int(size * 1.25) + 40
    if position == "middle":
        return 5, 0
    if position == "bottom":                           # above the captions (MarginV 620) and TikTok's buttons
        bottom = H - 900
        for m in sorted(marks or [], key=lambda r: -r[1]):
            if m[1] < bottom and m[1] + m[3] > bottom - height:
                bottom = m[1] - 24
        return 2, H - bottom
    if position == "auto" and box and box[1] >= height + 200:   # wide band (whole-frame layout): just above the picture
        align, bottom = 2, box[1] - 40
        for m in sorted(marks or [], key=lambda r: -r[1]):
            if m[1] < bottom and m[1] + m[3] > bottom - height:
                bottom = m[1] - 24
        return align, H - bottom
    top = 300 if position == "top" else max(300, (box[1] + 50) if box else 300)
    for m in sorted(marks or [], key=lambda r: r[1]):
        if m[1] < top + height and m[1] + m[3] > top:
            top = m[1] + m[3] + 24
    return 8, top


def _layout_chains(src_w: int, src_h: int, opts: dict[str, Any], vin: str,
                   fps: Optional[int] = FPS) -> tuple[list[str], Optional[tuple[int, int, int, int]]]:
    """ffmpeg filter chains that lay the footage out on the 9:16 frame (ending in [base]), and where
    the real picture sits (None = the whole frame)."""
    framing = resolve_framing(opts["framing"], src_w, src_h)
    rate = f",fps={fps}" if fps else ""
    if framing == "fill":
        return [f"{vin}scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1{rate}[base]"], None
    zoom = (opts.get("zoom") or DEFAULT_ZOOM) if framing == "zoom" else None
    box = fit_box(src_w, src_h, zoom)
    bx, by, fw, fh = box
    # sized from the decoded frame, not the probe: some files report a coded size (1920x1088) that is
    # a few pixels bigger than the picture, and a fixed crop of that size fails
    crop = (f"crop=w='min(iw,trunc(ih*{ZOOMS[zoom]['aspect']}/2)*2)':h=ih," if zoom else "")
    return [
        f"{vin}split[a][b]",
        f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=40,"
        f"eq=brightness=-0.18:saturation=0.85,setsar=1{rate}[bg]",
        f"[b]{crop}scale={fw}:{fh},setsar=1{rate}[fg]",
        f"[bg][fg]overlay=x={bx}:y={by}[base]",
    ], box


def _render_clip(qid: str, src: Path, media: dict[str, Any], win: dict[str, Any], words: list[dict[str, Any]],
                 opts: dict[str, Any], out_dir: Path, cid: str, info: Optional[dict[str, Any]] = None) -> float:
    """Render one clip; returns its final length (shorter than the window when pauses were cut).
    ``info`` gets ``spoken``: whether the clip has captions (then a hook only opens it, else it stays)."""
    s, e = win["start"], win["end"]
    src_dur = max(0.5, e - s)
    keep = [(0.0, src_dur)]
    if opts.get("tighten") and media["audio"]:
        keep = keep_ranges(src_dur, _silences(qid, src, s, src_dur))
    cut = len(keep) > 1 or keep[0] != (0.0, src_dur)
    dur = sum(b - a for a, b in keep) if cut else src_dur
    sel = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in keep)
    vin = "[cv]" if cut else "[0:v]"
    chains, box = _layout_chains(media["w"], media["h"], opts, vin)
    from backlot import branding
    # on the picture itself, never on the blurred band — so cropping the video can't remove it
    mark = branding.badge_for("clips", W, H, out_dir / f".{cid}_brand", box=box)
    fade = branding.fade_for("clips", dur)               # from black at the start, to black at the end
    vout = "[vf]" if fade else "[v]"
    pre = "[pre]" if mark else vout
    if cut:   # drop the long pauses; captions follow the new timeline
        chains.insert(0, f"[0:v]fps={FPS},select='{sel}',setpts=N/FRAME_RATE/TB[cv]")
    rel = []
    if opts["captions"] != "none" and words:
        for w in words:
            if w["start"] >= s - 0.05 and w["end"] <= e + 0.05:
                a, b = remap_time(w["start"] - s, keep), remap_time(w["end"] - s, keep)
                if a is not None and b is not None and b > a:
                    rel.append({"start": a, "end": b, "w": w["w"]})
    if info is not None:
        info["spoken"] = bool(rel)
    hook = None
    text = " ".join(str(win.get("hook") or "").split())
    if text and (win.get("look") or opts.get("hook", DEFAULT_HOOK) != "none"):
        look = hook_look(win.get("look"), opts.get("hook", DEFAULT_HOOK), opts.get("accent"))
        marks = mark_rects(mark[0], mark[1], mark[2]) if mark else []
        align, margin_v = hook_place(box, text, look["kind"], marks, look["position"], look["font"])
        # with captions it's a 3-second opener; without speech it stays, so the clip has words on screen
        hook = {"text": text, "kind": look["kind"], "font": look["font"], "color": look["color"],
                "until": min(dur, HOOK_SECONDS) if rel else dur, "align": align, "margin_v": margin_v}
    if rel or hook:
        (out_dir / f"{cid}.ass").write_text(build_ass(rel, opts["captions"], opts["accent"], dur, hook), encoding="utf-8")
        chains.append(f"[base]ass={cid}.ass,format=yuv420p{pre}")
    else:
        chains.append(f"[base]format=yuv420p{pre}")
    if media["audio"]:
        inputs = ["-ss", f"{s:.3f}", "-t", f"{src_dur:.3f}", "-i", str(src)]
        afade = branding.fade_filters(fade, dur)[1] if fade else \
            f"afade=t=in:st=0:d=0.08,afade=t=out:st={max(0.0, dur - 0.2):.2f}:d=0.2"
        asel = f"aselect='{sel}',asetpts=N/SR/TB," if cut else ""
        chains.append(f"[0:a]{asel}aresample=48000,{afade}[aout]")
    else:
        inputs = ["-ss", f"{s:.3f}", "-t", f"{src_dur:.3f}", "-i", str(src),
                  "-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        chains.append("[1:a]anull[aout]")
    if mark:
        png, mx, my = mark
        idx = inputs.count("-i")
        inputs += ["-i", str(png)]
        chains.append(f"[pre][{idx}:v]overlay={mx}:{my}:format=auto,format=yuv420p{vout}")
    if fade:   # last, so captions and watermark fade with the picture
        chains.append(f"[vf]{branding.fade_filters(fade, dur)[0]},format=yuv420p[v]")
    script = out_dir / f"{cid}.filter"
    script.write_text(";\n".join(chains), encoding="utf-8")
    out = out_dir / f"{cid}.mp4"
    _sh(qid, ["ffmpeg", "-y", "-loglevel", "error", *inputs, "-/filter_complex", script.name,
              "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.3f}",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", str(FPS),
              "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-movflags", "+faststart", out.name],
        cwd=out_dir, timeout=1800)
    _sh(qid, ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{min(max(1.0, fade + 0.4), dur / 2):.2f}", "-i", out.name,
              "-frames:v", "1", "-vf", "scale=360:-2", f"{cid}.jpg"], cwd=out_dir, timeout=120)
    if mark:
        shutil.rmtree(mark[0].parent, ignore_errors=True)
    return dur


PREVIEW_WORDS = ["This", "is", "how", "captions", "look"]
_thumbs: dict[str, bytes] = {}


def youtube_thumb(video_id: str) -> Optional[bytes]:
    """The video's YouTube thumbnail (kept in memory for the page's previews, never on disk)."""
    if not re.fullmatch(r"[\w-]{11}", video_id or ""):
        return None
    if video_id in _thumbs:
        return _thumbs[video_id]
    import requests
    for name in ("maxresdefault", "hqdefault"):
        try:
            r = requests.get(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg", timeout=10)
        except requests.RequestException:
            return None
        if r.status_code == 200 and len(r.content) > 2000:
            _thumbs[video_id] = r.content
            while len(_thumbs) > 8:
                _thumbs.pop(next(iter(_thumbs)))
            return r.content
    return None


def preview_jpg(form: dict[str, Any], image: Optional[bytes] = None, hook_text: str = "", width: int = 540) -> bytes:
    """One frame laid out exactly like a clip (framing, zoom, captions, hook, watermark) — made with the
    same filters as the real render, in a temporary folder that is deleted right after."""
    import io
    import tempfile
    from PIL import Image
    from backlot import branding
    opts = _clean_form({k: v for k, v in form.items() if k != "scenes"})
    with tempfile.TemporaryDirectory(prefix="owlcut-preview-") as tmp:
        t = Path(tmp)
        pic = None
        if image:
            try:
                pic = Image.open(io.BytesIO(image)).convert("RGB")
                pic.thumbnail((1920, 1920))
            except Exception:
                pic = None
        if pic is None:
            pic = branding._demo_picture(1920, 1080).convert("RGB")
        pic.save(t / "frame.png")
        chains, box = _layout_chains(pic.width, pic.height, opts, "[0:v]", fps=None)
        mark = branding.badge_for("clips", W, H, t, box=box)
        words = []
        if opts["captions"] != "none":
            words = [{"start": i * 0.4, "end": i * 0.4 + 0.35, "w": w} for i, w in enumerate(PREVIEW_WORDS)]
        hook = None
        text = " ".join(str(hook_text or "").split())[:80]
        if text and opts["hook"] != "none":
            marks = mark_rects(mark[0], mark[1], mark[2]) if mark else []
            align, margin_v = hook_place(box, text, opts["hook"], marks)
            hook = {"text": text, "kind": opts["hook"], "until": 5.0, "align": align, "margin_v": margin_v, "fade": False}
        pre = "[pre]" if mark else "[v]"
        if words or hook:
            (t / "p.ass").write_text(build_ass(words, opts["captions"], opts["accent"], 5.0, hook), encoding="utf-8")
            chains.append(f"[base]ass=p.ass{pre}")
        else:
            chains.append(f"[base]null{pre}")
        inputs = ["-i", "frame.png"]
        if mark:
            inputs += ["-i", str(mark[0])]
            chains.append(f"[pre][1:v]overlay={mark[1]}:{mark[2]}:format=auto[v]")
        chains.append(f"[v]scale={width}:-2,format=yuvj420p[out]")
        (t / "p.filter").write_text(";\n".join(chains), encoding="utf-8")
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-/filter_complex", "p.filter",
                            "-map", "[out]", "-frames:v", "1", "-q:v", "3", "p.jpg"],
                           cwd=t, capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not (t / "p.jpg").is_file():
            raise RuntimeError(f"preview failed: {r.stderr.strip()[-300:]}")
        return (t / "p.jpg").read_bytes()


SOURCE_DIRS_FILE = QUICK_DIR.parent / "source_dirs.json"   # folders where originals were found before
VOLUMES = Path("/Volumes")


def _remembered_dirs() -> list[str]:
    try:
        data = json.loads(SOURCE_DIRS_FILE.read_text(encoding="utf-8"))
        return [d for d in data if isinstance(d, str)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _remember_dir(folder: Path) -> None:
    dirs = [str(folder)] + [d for d in _remembered_dirs() if d != str(folder)]
    try:
        SOURCE_DIRS_FILE.write_text(json.dumps(dirs[:20], indent=1), encoding="utf-8")
    except OSError:
        pass


def _scan_volumes(name: str, deadline: float, max_depth: int = 7) -> list[str]:
    """External drives that Spotlight hasn't indexed (or doesn't index): a bounded walk by file name."""
    hits: list[str] = []
    try:
        vols = [v for v in VOLUMES.iterdir() if v.is_dir() and not v.is_symlink()]
    except OSError:
        return hits
    for vol in vols:
        base = len(vol.parts)
        for root, dirs, files in os.walk(vol, onerror=lambda e: None):
            if time.time() > deadline:
                return hits
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("System", "Library", "private")]
            if len(Path(root).parts) - base >= max_depth:
                dirs[:] = []
            if name in files:
                hits.append(os.path.join(root, name))
    return hits


def find_original(src_info: dict[str, Any]) -> Path:
    """The user's own copy of an uploaded video (OwlCut deletes its copy after cutting): found by file
    name — folders where originals were before, Spotlight, then external drives — and checked by
    length, so a different file with the same name isn't used."""
    name = str(src_info.get("name") or "")
    if not name:
        raise ValueError("This production doesn't know the name of the original file.")
    want = float(src_info.get("duration") or 0)

    def match(cands: list[str]) -> Optional[Path]:
        for f in cands:
            path = Path(f)
            if path.name != name or not path.is_file() or QUICK_DIR in path.parents:
                continue
            try:
                got = _probe(path)["duration"]
            except Exception:
                continue
            if not want or abs(got - want) < 1.5:
                _remember_dir(path.parent)
                return path
        return None

    hit = match([str(Path(d) / name) for d in _remembered_dirs()])
    if hit:
        return hit
    found: list[str] = []
    try:
        q = name.replace("\\", "\\\\").replace("'", "\\'")
        r = subprocess.run(["mdfind", f"kMDItemFSName == '{q}'"], capture_output=True, text=True, timeout=20)
        found = [ln for ln in r.stdout.splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    hit = match(found) or match(_scan_volumes(name, time.time() + 45))
    if hit:
        return hit
    raise ValueError(f"The original video \u201c{name}\u201d wasn't found on this Mac or on a connected drive "
                     "(OwlCut deletes its own copy after cutting). Connect the drive it's on, or put the file back "
                     "in any folder (e.g. Documents), and try again.")


def remove_captions(qid: str, cid: str) -> dict[str, Any]:
    """Render one clip again without the burned-in captions (they can't be erased from the video itself)."""
    return rerender(qid, cid, captions_off=True)


def clip_hook(doc: dict[str, Any], clip: dict[str, Any]) -> str:
    """The clip's hook text: set by the user, else (older scene clips) the title of its scene."""
    hook = clip.get("hook")
    opts = doc.get("options") or {}
    if hook is None and opts.get("mode") == "manual" and opts.get("hook", DEFAULT_HOOK) != "none":
        clips = doc.get("clips") or []
        idx = next((i for i, c in enumerate(clips) if c.get("id") == clip.get("id")), -1)
        scenes = opts.get("scenes") or []
        hook = (scenes[idx].get("title") or "") if 0 <= idx < len(scenes) else ""
    return " ".join(str(hook or "").split())


def hook_burned(doc: dict[str, Any], clip: dict[str, Any]) -> bool:
    """Whether the hook is part of the clip's picture. Clips are now rendered clean and the hook is drawn
    on when publishing; clips made before that have it burned in (as ``_render_clip`` drew it)."""
    if "hook_burned" in clip:
        return bool(clip["hook_burned"])
    return bool(clip_hook(doc, clip))


def _clip_spoken(doc: dict[str, Any], clip: dict[str, Any]) -> bool:
    """Whether the clip has captions (the hook then opens it for 3 seconds; without them it stays)."""
    if "spoken" in clip:
        return bool(clip["spoken"])
    return (doc.get("options") or {}).get("captions", "none") != "none" and clip.get("captions") != "none"


def set_hook(qid: str, cid: str, text: str, look: Any = None) -> dict[str, Any]:
    """Keep ``text`` as the clip's hook ("" removes it), in ``look`` ({kind, font, position, color}; None
    keeps the current look). The clip itself isn't touched: the hook is drawn on when publishing
    (``publish_video``), so the original video isn't needed. A clip made before that has its old hook
    in the picture: it is rendered clean once, from the original, and from then on works the same way."""
    text = " ".join(str(text or "").split())[:80]
    doc = _read(qid)
    clip = next((c for c in doc.get("clips") or [] if c["id"] == cid), None)
    if clip is None:
        raise KeyError(cid)
    if doc.get("status") == "running":
        raise ValueError("This production is still being made — wait for it to finish.")
    if hook_burned(doc, clip):
        src_info = doc.get("source") or {}
        if src_info.get("type") != "youtube":
            try:
                find_original(src_info)
            except ValueError:
                raise ValueError(
                    f"This clip was made before hooks were added at publish time, so its current hook is part of "
                    f"the picture. To change it this one time, OwlCut needs the original video "
                    f"“{src_info.get('name') or 'the original file'}”: connect the drive it's on, or put it "
                    f"back in any folder (e.g. Documents), and try again. After that, this clip's hook never needs "
                    f"the original again.")
        return rerender(qid, cid, hook=text, look=look)
    for c in doc.get("clips") or []:
        if c["id"] == cid:
            c["hook"] = text
            c["hook_burned"] = False                     # an older clean clip: say so, it now has a hook
            if isinstance(look, dict):
                c["hook_look"] = hook_look(look)
    _write(qid, doc)
    return _public(_read(qid))


def current_look(doc: dict[str, Any], clip: dict[str, Any]) -> dict[str, str]:
    o = doc.get("options") or {}
    return hook_look(clip.get("hook_look"), o.get("hook", DEFAULT_HOOK), o.get("accent") or "")


def _hook_layer(doc: dict[str, Any], text: str, look: dict[str, str], until: float, work: Path,
                fade: bool = True, start: float = 0.0) -> dict[str, Any]:
    """The hook as ``build_ass`` draws it, placed as the clip render would place it (clear of the
    picture's edge, the captions and the watermark)."""
    src = doc.get("source") or {}
    _, box = _layout_chains(int(src.get("width") or 1920), int(src.get("height") or 1080), doc["options"], "[0:v]", fps=None)
    from backlot import branding
    mark = branding.badge_for("clips", W, H, work / "brand", box=box)
    marks = mark_rects(mark[0], mark[1], mark[2]) if mark else []
    align, margin_v = hook_place(box, text, look["kind"], marks, look["position"], look["font"])
    return {"text": text, "kind": look["kind"], "font": look["font"], "color": look["color"],
            "until": until, "align": align, "margin_v": margin_v, "fade": fade, "start": start}


def hook_preview_jpg(qid: str, cid: str, text: str, look: Any, width: int = 540) -> bytes:
    """A still of the finished clip with this hook drawn on it, placed as the render would place it.
    The frame is taken after the first 3 seconds, so an older clip's burned-in hook doesn't show
    (one whose hook stays on screen the whole time shows it underneath — the note says so)."""
    import tempfile
    doc = _read(qid)
    clip = next((c for c in doc.get("clips") or [] if c["id"] == cid), None)
    if clip is None:
        raise KeyError(cid)
    video = _dir(qid) / "clips" / f"{cid}.mp4"
    if not video.is_file():
        raise KeyError(cid)
    opts = doc["options"]
    look = hook_look(look, opts.get("hook", DEFAULT_HOOK), opts.get("accent") or "")
    text = " ".join(str(text or "").split())[:80]
    with tempfile.TemporaryDirectory(prefix="owlcut-hookpv-") as tmp:
        t = Path(tmp)
        at = min(max(0.0, float(clip.get("duration") or 4) - 0.2), HOOK_SECONDS + 0.6)
        vf = f"scale={W}:{H}"
        if text:
            hook = _hook_layer(doc, text, look, 5.0, t, fade=False)
            (t / "h.ass").write_text(build_ass([], "none", opts.get("accent") or ACCENTS[0], 5.0, hook), encoding="utf-8")
            vf += ",setpts=PTS-STARTPTS,ass=h.ass"
        out = t / "p.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
                        "-vf", f"{vf},scale={width}:-2", "-q:v", "3", str(out)],
                       cwd=t, check=True, capture_output=True, timeout=60)
        return out.read_bytes()


_publish_lock = threading.Lock()
PUBLISH_DIR = "publish"                      # <production>/publish/<clip>.mp4: the clips with their hook drawn on


def publish_video(qid: str, cid: str) -> Path:
    """The clip as it gets posted: the saved clip with its hook drawn on (made once per hook and kept in
    ``publish/`` until the hook or the clip changes). Without a hook, or when the hook is already part of
    the picture, it's the saved clip itself. Only the saved clip is used — never the original video."""
    import hashlib
    doc = _read(qid)
    clip = next((c for c in doc.get("clips") or [] if c["id"] == cid), None)
    if clip is None:
        raise KeyError(cid)
    video = _dir(qid) / "clips" / f"{cid}.mp4"
    if not video.is_file():
        raise KeyError(cid)
    text = clip_hook(doc, clip)
    if not text or hook_burned(doc, clip):
        return video
    look = current_look(doc, clip)
    spoken = _clip_spoken(doc, clip)
    st = video.stat()
    from backlot import branding
    key = hashlib.sha1(json.dumps([text, look, spoken, st.st_size, st.st_mtime_ns, branding.get()],
                                  sort_keys=True, default=str).encode()).hexdigest()
    pub = _dir(qid) / PUBLISH_DIR
    out, stamp = pub / f"{cid}.mp4", pub / f"{cid}.key"
    with _publish_lock:
        try:
            if out.is_file() and stamp.read_text(encoding="utf-8") == key:
                return out
        except OSError:
            pass
        pub.mkdir(exist_ok=True)
        work = pub / f"_work_{cid}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        try:
            dur = float(clip.get("duration") or 0) or _probe(video)["duration"] or HOOK_SECONDS
            # after the fade from black, so the title doesn't sit on a black screen
            start = min(branding.fade_for("clips", dur), max(0.0, dur - 0.5))
            until = min(dur, start + HOOK_SECONDS) if spoken else dur
            hook = _hook_layer(doc, text, look, until, work, start=start)
            (work / "h.ass").write_text(build_ass([], "none", doc["options"].get("accent") or ACCENTS[0], dur, hook),
                                        encoding="utf-8")
            r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vf", "ass=h.ass,format=yuv420p",
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "copy",
                                "-movflags", "+faststart", "out.mp4"],
                               cwd=work, capture_output=True, text=True, timeout=1800)
            if r.returncode != 0 or not (work / "out.mp4").is_file():
                raise ValueError("Couldn't add the hook to the video: " + (r.stderr or "ffmpeg failed").strip()[-300:])
            (work / "out.mp4").replace(out)
            stamp.write_text(key, encoding="utf-8")
            return out
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _window_words(qid: str, src: Path, start: float, end: float, work: Path) -> list[dict[str, Any]]:
    """The speech of [start, end] of ``src`` with times on the source's timeline (for the captions)."""
    wav = work / "speech.wav"
    _sh(qid, ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{max(0.5, end - start):.3f}",
              "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
    _, words = _transcribe(qid, wav, end - start, work / "speech.json", report=False)
    return [{"start": w["start"] + start, "end": w["end"] + start, "w": w["w"]} for w in words]


def rerender(qid: str, cid: str, captions_off: bool = False, hook: Optional[str] = None,
             look: Any = None) -> dict[str, Any]:
    """Render one finished clip again, from the same stretch of YouTube or of the user's original file:
    without captions (``captions_off``) and/or with a new hook text (``hook``; None keeps the current one).
    The clip is rendered clean — the hook is only drawn on when publishing (``publish_video``).
    The new clip replaces the old one here and in OwlCutVideos. Nothing extra is kept."""
    doc = _read(qid)
    clips = doc.get("clips") or []
    idx = next((i for i, c in enumerate(clips) if c["id"] == cid), None)
    if idx is None:
        raise KeyError(cid)
    clip = clips[idx]
    if doc.get("status") == "running":
        raise ValueError("This production is still being made — wait for it to finish.")
    had_caps = clip.get("captions", doc["options"].get("captions")) != "none"
    if captions_off and not had_caps:
        raise ValueError("This clip has no captions.")
    new_hook = clip_hook(doc, clip) if hook is None else hook
    new_look = hook_look(look) if isinstance(look, dict) else clip.get("hook_look")
    if not _run_lock.acquire(blocking=False):
        raise ValueError("Another production is running — try again when it finishes.")
    d = _dir(qid)
    work = d / f"_redo_{cid}"
    try:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        src_info = doc["source"]
        caps = "none" if captions_off or not had_caps else doc["options"].get("captions") or "none"
        opts = dict(doc["options"], captions=caps)
        start, end = float(clip["start"]), float(clip["end"])
        if src_info.get("type") == "youtube":
            src = _download_section(qid, src_info["url"], work, "section", start, end)
            media = _probe(src)
            win_start, win_end = 0.0, min(end - start, media["duration"] or (end - start))
        else:
            src = find_original(src_info)
            media = _probe(src)
            win_start, win_end = start, min(end, media["duration"] or end)
        words = _window_words(qid, src, win_start, win_end, work) if caps != "none" and media["audio"] else []
        info: dict[str, Any] = {}
        dur = _render_clip(qid, src, media, {"start": win_start, "end": win_end, "hook": ""},
                           words, opts, work, cid, info)
        for ext in ("mp4", "jpg"):
            (work / f"{cid}.{ext}").replace(d / "clips" / f"{cid}.{ext}")
        ass = work / f"{cid}.ass"
        if ass.is_file():
            ass.replace(d / "clips" / f"{cid}.ass")
        else:
            (d / "clips" / f"{cid}.ass").unlink(missing_ok=True)
        doc = _read(qid)
        for c in doc.get("clips") or []:
            if c["id"] == cid:
                c.update(duration=round(dur, 2), rendered_at=time.time(), hook=new_hook, hook_look=new_look,
                         hook_burned=False, spoken=info.get("spoken", False),
                         size=(d / "clips" / f"{cid}.mp4").stat().st_size)
                if caps == "none":
                    c["captions"] = "none"
        _write(qid, doc)
        export(qid)
        return _public(_read(qid))
    except Cancelled:
        raise ValueError("Cancelled.")
    except RuntimeError as e:
        raise ValueError(f"Couldn't render the clip again: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _run_lock.release()


def bundle_zip(qid: str) -> Path:
    """All clips in one .zip, built in a temporary folder outside the project for one download
    (the caller deletes it after sending). Videos are already compressed, so they are stored, not deflated."""
    import tempfile
    import zipfile
    doc = _read(qid)
    d = _dir(qid)
    clips = [c for c in doc.get("clips") or [] if (d / "clips" / f"{c['id']}.mp4").is_file()]
    if not clips:
        raise KeyError("no clips")
    tmpdir = Path(tempfile.mkdtemp(prefix="owlcut-zip-"))
    out = tmpdir / f"{qid}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for c in clips:                                  # each clip as it gets posted: with its hook
            z.write(publish_video(qid, c["id"]), f"{c['id']} - {_slug(c.get('title') or c['id'])}.mp4")
    return out
    tmp = d / f"clips.zip.{uuid.uuid4().hex[:6]}.tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for c in clips:
            z.write(d / "clips" / f"{c['id']}.mp4", f"{c['id']} - {_slug(c.get('title') or c['id'])}.mp4")
    tmp.replace(out)
    return out
