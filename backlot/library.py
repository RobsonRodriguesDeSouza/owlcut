"""Everything saved in Documents/OwlCutVideos, ready to post.

Lists the productions OwlCut mirrored into the output folder (see ``exports``),
serves their videos and covers, and keeps, per video and per social network,
the post text (title, caption, hashtags) and whether it was posted.

Paths from the browser are always relative to the output root and are checked
to stay inside it.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from backlot import exports
from backlot.clipper import LIMITS, PLATFORMS, _clean_tags

BACKLOT_DIR = Path(__file__).resolve().parents[1] / ".backlot"
POSTS_FILE = BACKLOT_DIR / "saved_posts.json"
DEFAULTS_FILE = BACKLOT_DIR / "post_defaults.json"
# ready-made endings for the caption: a question gets people commenting
QUESTIONS = [
    "Which moment was the best? 👇",
    "Would you do this? 🤔",
    "Rate it from 1 to 10 👇",
    "Did you notice this? 👀",
    "What would you have done? 👇",
]
THUMBS_DIR = BACKLOT_DIR / "thumbs" / "saved"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}
POST_PLATFORMS = ["tiktok", "reels", "shorts"]
KIT_DIR = "Publishing kit"
_lock = threading.Lock()
_STAMP = re.compile(r"_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})(?: \(\d+\))?$")


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------

def resolve(rel: str) -> Path:
    """A video inside the output folder; ValueError for anything else."""
    rel = str(rel or "").strip()
    if not rel or rel.startswith(("/", "~")) or "\x00" in rel:
        raise ValueError("Invalid path.")
    base = exports.root().resolve()
    path = (base / rel).resolve()
    if base not in path.parents:
        raise ValueError("Invalid path.")
    if path.suffix.lower() not in VIDEO_EXT:
        raise ValueError("Not a video.")
    if not path.is_file():
        raise KeyError(rel)
    return path


def _rel(path: Path) -> str:
    return str(path.relative_to(exports.root()))


def _title_and_date(folder_name: str) -> tuple[str, Optional[str]]:
    m = _STAMP.search(folder_name)
    if not m:
        return folder_name, None
    title = folder_name[: m.start()]
    title = re.sub(r"^Quick clips\s*[—-]\s*", "", title)
    title = re.sub(r"_\d{14}$", "", title)             # quick clips keep the upload's timestamp in the name
    return title.strip() or folder_name, f"{m.group(1)} {m.group(2)}:{m.group(3)}"


def _clip_label(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"\s*\((?:9x16|4x5|16x9|1x1)\)$", "", stem)
    return re.sub(r"^\d{1,3}\s*-\s*", "", stem).strip() or stem


# ---------------------------------------------------------------------------
# post state
# ---------------------------------------------------------------------------

def _load_posts() -> dict[str, Any]:
    try:
        data = json.loads(POSTS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_posts(data: dict[str, Any]) -> None:
    POSTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = POSTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(POSTS_FILE)


def quick_clip_for(rel: str) -> Optional[tuple[str, str]]:
    """(quick-clips id, clip id) a video in OwlCutVideos was exported from, when it's a local quick clip:
    its folder is in the export index under clips:quick:<id> and its name starts with the clip number."""
    path = resolve(rel)
    m = re.match(r"(\d{2}) - ", path.name)
    if not m:
        return None
    folder = str(path.parent.relative_to(exports.root()))
    for key, val in exports._load_index(exports.root()).items():
        if val == folder and key.startswith("clips:quick:"):
            qid = key.split(":", 2)[2]
            try:
                from backlot import quickclips
                clips = quickclips._read(qid).get("clips") or []
            except (KeyError, OSError, ValueError):
                return None
            n = int(m.group(1))
            return (qid, clips[n - 1]["id"]) if 0 < n <= len(clips) else None
    return None


def caption_state(rel: str) -> Optional[dict[str, Any]]:
    """Whether the burned-in captions of this video can be removed (a local quick clip that has them)."""
    try:
        hit = quick_clip_for(rel)
        if not hit:
            return None
        from backlot import quickclips
        doc = quickclips._read(hit[0])
        clip = next(c for c in doc.get("clips") or [] if c["id"] == hit[1])
        has = doc["options"].get("captions", "none") != "none" and clip.get("captions") != "none"
        hook = quickclips.clip_hook(doc, clip)
        burned = quickclips.hook_burned(doc, clip)
        return {"has_captions": has, "source": (doc.get("source") or {}).get("type") or "", "hook": hook,
                "look": quickclips.current_look(doc, clip),
                # older clips: the hook is part of the picture (changing it needs the original once);
                # newer ones are clean and get the hook when they're downloaded or sent
                "hook_burned": burned,
                # a burned-in hook that stays on screen the whole clip shows under the editor's preview
                "hook_stays": burned and bool(hook) and not has}
    except (KeyError, OSError, ValueError, StopIteration):
        return None


def remove_captions(rel: str) -> dict[str, Any]:
    hit = quick_clip_for(rel)
    if not hit:
        raise ValueError("Captions can only be removed from clips made with the Local engine.")
    from backlot import quickclips
    quickclips.remove_captions(*hit)
    return post_state(rel)


def hook_ideas(rel: str, fresh: bool = False, engine: str = "auto", model: str = "") -> dict[str, Any]:
    """An analysis of the clip's speech and sound, and three on-screen hooks (cached per file)."""
    from backlot import hook_ideas as hi
    path = resolve(rel)
    caps = caption_state(rel) or {}
    try:
        return hi.analyze(rel, path, _clip_label(path.name), caps.get("hook") or "",
                          bool(caps.get("has_captions")), fresh=bool(fresh),
                          engine=engine if engine in ("auto", "ollama", "claude") else "auto",
                          model=str(model or "")[:100] or None)
    except RuntimeError as e:
        raise ValueError(str(e))


def set_hook(rel: str, text: str, look: Any = None) -> dict[str, Any]:
    hit = quick_clip_for(rel)
    if not hit:
        raise ValueError("A hook can only be put on clips made with the Local engine.")
    from backlot import quickclips
    quickclips.set_hook(*hit, text, look)
    path = resolve(rel)
    (path.parent / WITH_HOOK_DIR / path.name).unlink(missing_ok=True)   # made again when it's next shown
    return post_state(rel)


def publish_path(rel: str) -> Path:
    """The file to post for a saved video: with its hook drawn on, for a local quick clip that has one."""
    path = resolve(rel)
    hit = quick_clip_for(rel)
    if not hit:
        return path
    from backlot import quickclips
    try:
        out = quickclips.publish_video(*hit)
    except KeyError:
        return path                                   # the app's own copy is gone: post the saved one
    # without a hook to add it's the app's own copy of this same clip: the saved file is the one to post
    return out if out.parent.name == quickclips.PUBLISH_DIR else path


def hook_preview(rel: str, text: str, look: Any = None) -> bytes:
    hit = quick_clip_for(rel)
    if not hit:
        raise ValueError("A hook can only be previewed on clips made with the Local engine.")
    from backlot import quickclips
    try:
        return quickclips.hook_preview_jpg(*hit, text, look)
    except subprocess.SubprocessError as e:
        raise ValueError("Couldn't draw the preview.") from e


def post_defaults() -> dict[str, Any]:
    """What every new post starts with: the niche hashtags saved once, plus the question ideas."""
    try:
        data = json.loads(DEFAULTS_FILE.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    return {"hashtags": _clean_tags(data.get("hashtags", [])), "questions": QUESTIONS}


def save_post_defaults(body: dict[str, Any]) -> dict[str, Any]:
    tags = _clean_tags(body.get("hashtags"))
    if len(tags) > 30:
        raise ValueError("Use at most 30 hashtags.")
    with _lock:
        DEFAULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DEFAULTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"hashtags": tags}, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(DEFAULTS_FILE)
    return post_defaults()


def post_state(rel: str) -> dict[str, Any]:
    path = resolve(rel)
    saved = _load_posts().get(rel) or {}
    defaults = post_defaults()
    label = _clip_label(path.name)
    out = {}
    for p in POST_PLATFORMS:
        e = saved.get(p) or {}
        out[p] = {
            "title": str(e.get("title", label))[: LIMITS[p].get("title", 200)],
            "caption": str(e.get("caption", label)),
            # a post never edited starts with the saved niche hashtags
            "hashtags": _clean_tags(e["hashtags"]) if "hashtags" in e
            else defaults["hashtags"][: LIMITS[p].get("hashtags", 30)],
            "posted": bool(e.get("posted")),
            "posted_at": e.get("posted_at"),
            "sent_at": e.get("sent_at"),
            "publish_id": e.get("publish_id"),
        }
    return {"path": rel, "name": path.name, "label": label, "size": path.stat().st_size,
            "platforms": POST_PLATFORMS, "labels": {p: PLATFORMS[p]["label"] for p in POST_PLATFORMS},
            "limits": {p: LIMITS[p] for p in POST_PLATFORMS}, "posts": out, "defaults": defaults,
            "captions": caption_state(rel), "hook_ideas": _cached_ideas(rel, path),
            "hook_options": _hook_options()}


def _hook_options() -> dict[str, Any]:
    from backlot import quickclips
    return quickclips.hook_options()


def _cached_ideas(rel: str, path: Path) -> Optional[dict[str, Any]]:
    from backlot import hook_ideas as hi
    try:
        return hi.cached(rel, path)
    except OSError:
        return None


def save_post(rel: str, platform: str, body: dict[str, Any]) -> dict[str, Any]:
    resolve(rel)
    if platform not in POST_PLATFORMS:
        raise ValueError("Unknown network.")
    lim = LIMITS[platform]
    entry: dict[str, Any] = {}
    if "title" in body and "title" in lim:
        title = str(body.get("title") or "").strip()
        if len(title) > lim["title"]:
            raise ValueError(f"The title is longer than {lim['title']} characters.")
        entry["title"] = title
    if "caption" in body:
        caption = str(body.get("caption") or "")
        if len(caption) > lim["caption"]:
            raise ValueError(f"The caption is longer than {lim['caption']} characters.")
        entry["caption"] = caption
    if "hashtags" in body:
        tags = _clean_tags(body.get("hashtags"))
        if len(tags) > lim["hashtags"]:
            raise ValueError(f"Use at most {lim['hashtags']} hashtags.")
        entry["hashtags"] = tags
    if "posted" in body:
        entry["posted"] = bool(body.get("posted"))
        entry["posted_at"] = time.time() if entry["posted"] else None
    with _lock:
        data = _load_posts()
        data.setdefault(rel, {}).setdefault(platform, {}).update(entry)
        _save_posts(data)
    return post_state(rel)["posts"][platform]


# ---------------------------------------------------------------------------
# listing
# ---------------------------------------------------------------------------

def list_saved() -> list[dict[str, Any]]:
    """Productions in the output folder, newest first, each with its videos (the publishing-kit
    duplicates are left out: they are the same clips)."""
    base = exports.root()
    if not base.is_dir():
        return []
    posts = _load_posts()
    out = []
    for kind, cat in exports.CATEGORIES.items():
        cdir = base / cat
        if not cdir.is_dir():
            continue
        for folder in cdir.iterdir():
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            videos = []
            for f in sorted(folder.iterdir()):
                if f.is_file() and f.suffix.lower() in VIDEO_EXT and not f.name.startswith("."):
                    rel = _rel(f)
                    st = f.stat()
                    done = [p for p in POST_PLATFORMS if ((posts.get(rel) or {}).get(p) or {}).get("posted")]
                    videos.append({"path": rel, "name": f.name, "label": _clip_label(f.name),
                                   "size": st.st_size, "posted": done})
            if not videos:
                continue
            title, when = _title_and_date(folder.name)
            out.append({"folder": _rel(folder), "kind": kind, "category": cat, "title": title,
                        "date": when, "mtime": folder.stat().st_mtime,
                        "has_kit": (folder / KIT_DIR).is_dir(), "videos": videos})
    out.sort(key=lambda p: p["mtime"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# covers, Finder
# ---------------------------------------------------------------------------

def thumb(rel: str) -> Path:
    path = resolve(rel)
    st = path.stat()
    key = hashlib.sha1(f"{path}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:16]
    out = THUMBS_DIR / f"{key}.jpg"
    if out.is_file():
        return out
    if not shutil.which("ffmpeg"):
        raise KeyError("no ffmpeg")
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    for at in ("3", "1", "0"):                       # well past the fade from black, if the clip is long enough
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", at, "-i", str(path), "-frames:v", "1",
                        "-vf", "scale=360:-2", "-q:v", "4", str(tmp)], capture_output=True, timeout=30)
        if tmp.is_file() and tmp.stat().st_size:
            tmp.replace(out)
            return out
    raise KeyError("no frame")


WITH_HOOK_DIR = "With hook"


def reveal(rel: str) -> bool:
    """Select the file in Finder (the server runs on the user's own Mac). A clip with a hook to add is
    shown as it gets posted: a copy with the hook, in the "With hook" folder next to it."""
    path = resolve(rel)
    final = publish_path(rel)
    if final != path:
        dest = path.parent / WITH_HOOK_DIR / path.name
        dest.parent.mkdir(exist_ok=True)
        exports._place(final, dest)
        if dest.is_file():
            path = dest
    else:
        (path.parent / WITH_HOOK_DIR / path.name).unlink(missing_ok=True)   # no hook any more: no stale copy
    if shutil.which("open"):
        subprocess.Popen(["open", "-R", str(path)])
        return True
    return False


def mark_sent(rel: str, platform: str, publish_id: str) -> None:
    """Remember that the video went to the network's inbox (TikTok drafts)."""
    with _lock:
        data = _load_posts()
        e = data.setdefault(rel, {}).setdefault(platform, {})
        e["sent_at"] = time.time()
        e["publish_id"] = publish_id
        _save_posts(data)


# ---------------------------------------------------------------------------
# productions list (Library page)
# ---------------------------------------------------------------------------

_QUICK_PREFIX = re.compile(r"^(?:Quick clips|Clips)\s*[—-]\s*")


def _theme(title: str) -> str:
    t = _QUICK_PREFIX.sub("", title or "").strip()
    return re.sub(r"_\d{14}$", "", t).strip() or (title or "")


def _agent_clip_count(project_id: str) -> int:
    from lib.paths import PROJECTS_DIR
    pdir = PROJECTS_DIR / project_id
    rdir = pdir / "renders" / "clips"
    if rdir.is_dir():
        ids = {f.stem.partition("_")[0] for f in rdir.iterdir() if f.suffix.lower() in VIDEO_EXT}
        if ids:
            return len(ids)
    try:
        doc = json.loads((pdir / "clips" / "clips.json").read_text(encoding="utf-8"))
        return len([c for c in doc.get("clips") or [] if c.get("selected") or c.get("status") == "rendered"])
    except (OSError, ValueError, TypeError):
        return 0


def productions(job_list: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """Every clips production (local quick clips, AI-agent clips) and every ranking, newest first.
    Cancelled ones and the ones still running are left out (the Library lists those on their own)."""
    from backlot import quickclips, ranking

    out: list[dict[str, Any]] = []
    for q in quickclips.list_all():
        if q.get("status") not in ("done", "error"):
            continue
        try:
            clips = quickclips._read(q["id"]).get("clips") or []
        except (KeyError, OSError, ValueError):
            clips = []
        first = clips[0].get("id") if clips and isinstance(clips[0], dict) else None
        out.append({"kind": "quick", "id": q["id"], "theme": _theme(q.get("title") or q["id"]),
                    "count": int(q.get("clip_count") or len(clips)), "unit": "clips", "engine": "Local",
                    "status": "done" if q.get("status") == "done" else "failed",
                    "created_at": q.get("created_at") or q.get("updated_at") or 0,
                    "thumb": f"/api/quickclips/{q['id']}/thumb/{first}" if first else "",
                    "open": f"/clips/quick/{q['id']}"})
    for j in job_list or []:
        if j.get("kind") != "clips" or j.get("status") != "done":     # the rest is under "In progress"/"Cancelled"
            continue
        pid = j.get("project_id") or j["id"]
        out.append({"kind": "clips", "id": j["id"], "theme": _theme(j.get("title") or pid),
                    "count": _agent_clip_count(pid), "unit": "clips", "engine": "AI agent",
                    "status": "done",
                    "created_at": j.get("created_at") or j.get("updated_at") or 0,
                    "thumb": "", "open": f"/clips/{j['id']}"})
    for r in ranking.list_all():
        if not r.get("has_video"):
            continue
        doc = {}
        try:
            doc = ranking.get(r["id"])
        except (KeyError, ValueError, OSError):
            pass
        out.append({"kind": "ranking", "id": r["id"], "theme": r.get("title") or r["id"],
                    "count": int(r.get("entries") or 0), "unit": "entries", "engine": "Ranking",
                    "status": "done", "created_at": doc.get("created_at") or r.get("updated_at") or 0,
                    "thumb": r.get("thumbnail") or "", "open": f"/ranking/{r['id']}"})
    out.sort(key=lambda p: p["created_at"] or 0, reverse=True)
    return out
