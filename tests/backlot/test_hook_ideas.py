"""Hook ideas on the Publish screen (backlot/hook_ideas.py) and putting a hook on a finished clip."""

from __future__ import annotations

import shutil
import subprocess
import time

import pytest

from backlot import hook_ideas as hi
from backlot import library, uploads
from backlot import quickclips as qc

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def test_audio_facts_read_the_waveform_and_speech():
    rms = [-50, -50, -48] + [-30] * 10 + [-12, -30, -30, -30, -10, -30, -30]
    segs = [{"start": 3.2, "end": 8.0, "text": "one two three four"}, {"start": 9, "end": 12, "text": "five six"}]
    f = hi.audio_facts(rms, segs, len(rms))
    assert f["first_speech_at_s"] == 3.2
    assert f["loud_moments_s"] == [13, 17]                       # the jumps, loudest first then sorted
    assert f["opening_vs_average_db"] < -10                       # a quiet start
    assert f["words_per_minute"] == round(6 * 60 / 7.8)
    assert hi.audio_facts([], [], 10)["first_speech_at_s"] is None


def test_prompt_carries_the_facts_and_the_current_hook():
    heard = {"lines": ["[0.0-1.2] No way"], "facts": {"duration_s": 30}, "language": "en"}
    p = hi.build_prompt("Car chase", heard, "Watch this", True)
    assert "No way" in p and "Watch this" in p and '"duration_s": 30' in p and "exactly 3 hooks" in p


def test_ideas_are_cached_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "CACHE_FILE", tmp_path / "ideas.json")
    video = tmp_path / "01 - clip.mp4"
    video.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(hi, "listen", lambda v: {"lines": [], "facts": {"duration_s": 1}, "language": "en"})
    def fake(prompt):
        calls.append(prompt)
        return {"summary": "s", "opening_score": 5, "opening": "o", "best_moment": {"at": 1, "why": "w"}, "tips": [],
                "hooks": [{"text": f'"Hook {i}"', "angle": "a", "why": "w"} for i in range(4)]}
    monkeypatch.setattr(hi, "ask_claude", fake)
    monkeypatch.setattr(hi, "ollama_model", lambda m=None: None)
    a = hi.analyze("x/01 - clip.mp4", video, "clip")
    assert [h["text"] for h in a["hooks"]] == ["Hook 0", "Hook 1", "Hook 2"]
    assert hi.analyze("x/01 - clip.mp4", video, "clip") == a and len(calls) == 1    # from the cache
    hi.analyze("x/01 - clip.mp4", video, "clip", fresh=True)
    assert len(calls) == 2
    video.write_bytes(b"changed")                                                  # a new render: stale
    assert hi.cached("x/01 - clip.mp4", video) is None


def test_local_model_is_used_when_ollama_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "CACHE_FILE", tmp_path / "ideas.json")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(hi, "listen", lambda v: {"lines": [], "facts": {}, "language": "en"})
    monkeypatch.setattr(hi, "ollama_model", lambda m=None: "gemma4:12b")
    monkeypatch.setattr(hi, "ask_claude", lambda p: pytest.fail("Claude must not be asked"))
    monkeypatch.setattr(hi, "ask_ollama", lambda p, m: {"summary": "s", "opening_score": "12", "best_moment": {"at": "x"},
                                                       "tips": ["a", "", "b", "c", "d"],
                                                       "hooks": [{"text": "One", "angle": " Shock/"}, {"text": ""}]})
    a = hi.analyze("v", video, "t")
    assert a["engine"] == "Local · gemma4:12b"
    assert a["opening_score"] == 10 and a["best_moment"] is None and a["tips"] == ["a", "b", "c"]
    assert a["hooks"] == [{"text": "One", "angle": "shock", "why": ""}]
    monkeypatch.setattr(hi, "ollama_model", lambda m=None: None)
    with pytest.raises(RuntimeError, match="Ollama"):
        hi.analyze("v", video, "t", fresh=True, engine="ollama")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_a_hook_can_be_put_on_a_finished_clip(tmp_path, monkeypatch):
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path / "quick")
    monkeypatch.setattr(uploads, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(uploads, "find_local", lambda *a: None)
    monkeypatch.setenv("OWLCUT_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(library, "POSTS_FILE", tmp_path / "posts.json")
    monkeypatch.setattr(library, "DEFAULTS_FILE", tmp_path / "defaults.json")
    monkeypatch.setattr(hi, "CACHE_FILE", tmp_path / "ideas.json")
    src = tmp_path / "mine.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=12",
                    "-c:v", "libx264", "-y", str(src)], check=True)
    data = src.read_bytes()
    uid = uploads.start("mine.mp4", len(data))["id"]
    uploads.append(uid, 0, [data])
    uploads.finish(uid)
    qid = qc.create({"upload_id": uid, "mode": "manual", "captions": "none", "hook": "none", "tighten": False,
                     "scenes": [{"start": 2, "end": 6, "title": ""}]})["id"]
    deadline = time.time() + 120
    while time.time() < deadline and qc.get(qid)["status"] == "running":
        time.sleep(0.3)
    assert qc.get(qid)["status"] == "done"
    rel = library.list_saved()[0]["videos"][0]["path"]
    assert library.post_state(rel)["captions"]["hook"] == ""
    # the hook is kept, not burned in: the original video is never needed for it
    monkeypatch.setattr(qc, "find_original", lambda info: pytest.fail("the original must not be needed"))
    jpg = library.hook_preview(rel, "Nobody saw this coming", {"kind": "dark", "position": "bottom"})
    assert jpg[:2] == b"\xff\xd8"                                            # a JPEG still, nothing rendered
    doc = qc._read(qid)                                                     # a clip made before the change
    for k in ("hook", "hook_burned", "spoken"):
        doc["clips"][0].pop(k, None)
    qc._write(qid, doc)
    assert library.post_state(rel)["captions"]["hook_burned"] is False
    clip_file = tmp_path / "quick" / qid / "clips" / "q01.mp4"
    before = clip_file.stat().st_mtime_ns
    st = library.set_hook(rel, "Nobody saw this coming")
    assert st["captions"]["hook"] == "Nobody saw this coming" and st["captions"]["hook_burned"] is False
    assert clip_file.stat().st_mtime_ns == before                            # the saved clip stays clean
    assert not (tmp_path / "quick" / qid / "clips" / "q01.ass").exists()
    # publishing draws it on: a new file, made once and reused
    out = library.publish_path(rel)
    assert out != library.resolve(rel) and out.parent.name == "publish" and out.stat().st_size > 0
    assert qc._probe(out)["duration"] == pytest.approx(qc._probe(clip_file)["duration"], abs=0.2)
    made = out.stat().st_mtime_ns
    assert library.publish_path(rel).stat().st_mtime_ns == made
    st = library.set_hook(rel, "Nobody saw this coming", {"kind": "color", "font": "Impact", "position": "middle",
                                                          "color": "#ff2d55"})
    assert st["captions"]["look"] == {"kind": "color", "font": "Impact", "position": "middle", "color": "#FF2D55"}
    assert library.publish_path(rel).stat().st_mtime_ns != made              # a new look: drawn again
    # Show in Finder shows the copy with the hook
    library.publish_path(rel)                                                # drawn first, as the button does
    opened = []
    with monkeypatch.context() as m:
        m.setattr(library.subprocess, "Popen", lambda cmd, **kw: opened.append(cmd))
        library.reveal(rel)
    assert opened[-1][-1].endswith("/With hook/" + library.resolve(rel).name)
    st = library.set_hook(rel, "")
    assert st["captions"]["hook"] == ""
    assert library.publish_path(rel) == library.resolve(rel)                 # no hook: the clip itself
    assert not (library.resolve(rel).parent / "With hook" / library.resolve(rel).name).exists()

    # a clip made before this change has its hook in the picture: changing it renders it clean once
    doc = qc._read(qid)
    doc["clips"][0].update(hook="Old title", hook_burned=True)
    qc._write(qid, doc)
    assert library.post_state(rel)["captions"]["hook_burned"] is True
    assert library.publish_path(rel) == library.resolve(rel)                 # never drawn twice
    monkeypatch.setattr(qc, "find_original", lambda info: (_ for _ in ()).throw(ValueError("missing")))
    with pytest.raises(ValueError, match="one time"):
        library.set_hook(rel, "New title")
    monkeypatch.setattr(qc, "find_original", lambda info: src)
    st = library.set_hook(rel, "New title")
    assert st["captions"]["hook"] == "New title" and st["captions"]["hook_burned"] is False
    assert not (tmp_path / "quick" / qid / "clips" / "q01.ass").exists()     # rendered clean
    assert not list((tmp_path / "quick" / qid).glob("_redo_*"))
    assert library.publish_path(rel).parent.name == "publish"


def test_the_chosen_local_model_wins_when_installed(monkeypatch):
    monkeypatch.setattr(hi, "local_models", lambda: ["gemma4:12b", "qwen3:8b", "llama3.1:8b"])
    monkeypatch.delenv("OWLCUT_HOOK_MODEL", raising=False)
    assert hi.ollama_model() == "gemma4:12b"
    assert hi.ollama_model("qwen3:8b") == "qwen3:8b"
    assert hi.ollama_model("not-installed") == "gemma4:12b"


def test_hook_look_is_validated_and_placed():
    assert qc.hook_look({"kind": "nope", "font": "Comic", "position": "left", "color": "red"}) == \
        {"kind": "box", "font": "Arial Black", "position": "auto", "color": "#FFD400"}
    assert qc.hook_place(None, "Short hook", "box", [], "middle") == (5, 0)
    align, mv = qc.hook_place(None, "Short hook", "box", [], "bottom")
    assert align == 2 and mv == 900                                           # above the captions
    assert qc.hook_place(None, "Short hook", "box", [], "top") == (8, 300)
    # a narrow font fits more letters per line
    long = "This is a fairly long hook that needs wrapping"
    assert len(qc.wrap_hook(long, 66, False, font="Impact")) <= len(qc.wrap_hook(long, 66, False))
